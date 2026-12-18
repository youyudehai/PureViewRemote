// Windows HDR capture. Only planar 8-bit SDR crosses the pipe to FFmpeg.
// The input stays in floating-point scRGB until the GPU finishes tone mapping.
#include <windows.h>
#include <d3d11.h>
#include <d3dcompiler.h>
#include <dxgi1_5.h>
#include <wrl/client.h>
#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdint>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>
#include "hdr_desktop.h"
#include "hdr_cursor.h"

#pragma comment(lib, "winmm.lib")

namespace {
using Microsoft::WRL::ComPtr;

void requireOk(HRESULT result, const char* operation) {
    if (FAILED(result)) {
        std::fprintf(stderr, "%s failed (0x%08lx)\n", operation, static_cast<unsigned long>(result));
        throw std::runtime_error(operation);
    }
}

// One thread writes one 2x2 block. No intermediate 8-bit RGB surface or CPU
// per-pixel conversion. The output uses the BT.709 matrix and studio range.
const char shader[] = R"HLSL(
cbuffer Parameters : register(b0) {
    uint width, height, fullChroma, rotation;
    float whiteScale;
    int2 cursorOffset;
    uint showCursor;
};
Texture2D<float4> desktop : register(t0);
Texture2D<float4> mouseImage : register(t1);
SamplerState bilinear : register(s0);
RWBuffer<uint> planes : register(u0);

float3 toSDR(uint2 at) {
    float2 uv = (float2(at) + 0.5) / float2(width, height);
    float2 upright = uv;
    if (rotation == 2) uv = float2(uv.y, 1.0 - uv.x);
    if (rotation == 3) uv = 1.0 - uv;
    if (rotation == 4) uv = float2(1.0 - uv.y, uv.x);
    float3 rgb = desktop.SampleLevel(bilinear, uv, 0).rgb * whiteScale;
    // Pull out-of-gamut negative scRGB values toward neutral at constant luma.
    float low = min(rgb.r, min(rgb.g, rgb.b));
    if (low < 0.0) {
        float luma = max(0.0, dot(rgb, float3(.2126, .7152, .0722)));
        rgb = (rgb - low) * (luma / (luma - low));
    }
    // Preserve midtones, smoothly compress highlights using one gain for
    // all channels so bright saturated colors do not turn into white.
    float peak = max(rgb.r, max(rgb.g, rgb.b));
    const float knee = 0.60;
    if (peak > knee) {
        float d = peak - knee;
        rgb *= (knee + d / (1.0 + d / (1.0 - knee))) / peak;
    }
    // BT.709 OETF, followed by optional SDR pointer composition.
    rgb = max(rgb, 0.0);
    rgb = lerp(4.5 * rgb, 1.099 * pow(rgb, 0.45) - 0.099, step(0.018, rgb));
    if (showCursor != 0) {
        uint w, h;
        desktop.GetDimensions(w, h);
        float2 size = (rotation == 2 || rotation == 4) ? float2(h,w) : float2(w,h);
        int2 p = int2(upright * size) - cursorOffset;
        float4 pointer = mouseImage.Load(int3(p,0)); // out of bounds reads zero
        rgb = pointer.rgb + (1.0 - pointer.a) * rgb;
    }
    return saturate(rgb);
}

float2 writePixel(uint2 xy) {
    float3 rgb = toSDR(xy);
    float y = dot(rgb, float3(.2126, .7152, .0722));
    uint offset = xy.y * width + xy.x;
    planes[offset] = uint(round(16.0 + 219.0 * y));
    float2 uv = 128.0 + 112.0 * (rgb.br - y) / float2(.9278, .7874);
    if (fullChroma != 0) {
        planes[width * height + offset] = uint(round(uv.x));
        planes[2 * width * height + offset] = uint(round(uv.y));
    }
    return uv;
}

[numthreads(8,8,1)]
void main(uint3 id : SV_DispatchThreadID) {
    uint2 xy = id.xy * 2;
    if (xy.x >= width || xy.y >= height) return;
    float2 uv = writePixel(xy);
    uv += writePixel(xy + uint2(1,0));
    uv += writePixel(xy + uint2(0,1));
    uv += writePixel(xy + uint2(1,1));
    if (fullChroma == 0) {
        uint offset = width * height + id.y * (width / 2) + id.x;
        planes[offset] = uint(round(uv.x * 0.25));
        planes[offset + width * height / 4] = uint(round(uv.y * 0.25));
    }
}
)HLSL";

struct Params {
    UINT width, height, fullChroma, rotation;
    float whiteScale;
    int cursorX, cursorY;
    UINT showCursor;
};
static_assert(sizeof(Params) == 32);

class Mapper {
    ID3D11DeviceContext* ctx;
    Params settings;
    ComPtr<ID3D11ComputeShader> program;
    ComPtr<ID3D11SamplerState> sampler;
    ComPtr<ID3D11Buffer> constants, output, readback;
    ComPtr<ID3D11UnorderedAccessView> target;
    UINT bytes;
public:
    Mapper(ID3D11Device* device, ID3D11DeviceContext* context, Params params)
        : ctx(context), settings(params) {
        ComPtr<ID3DBlob> code, error;
        HRESULT hr = D3DCompile(shader, sizeof(shader) - 1, "HDR", nullptr, nullptr,
                                "main", "cs_5_0", D3DCOMPILE_OPTIMIZATION_LEVEL3, 0, &code, &error);
        if (FAILED(hr) && error) std::fprintf(stderr, "%s\n", static_cast<char*>(error->GetBufferPointer()));
        requireOk(hr, "Compile tone mapper");
        requireOk(device->CreateComputeShader(code->GetBufferPointer(), code->GetBufferSize(),
                                              nullptr, &program), "Create tone mapper");
        D3D11_SAMPLER_DESC desc{};
        desc.Filter = D3D11_FILTER_MIN_MAG_LINEAR_MIP_POINT;
        desc.AddressU = desc.AddressV = desc.AddressW = D3D11_TEXTURE_ADDRESS_CLAMP;
        desc.ComparisonFunc = D3D11_COMPARISON_NEVER;
        desc.MaxAnisotropy = 1;
        requireOk(device->CreateSamplerState(&desc, &sampler), "Sampler");
        D3D11_BUFFER_DESC b{};
        b.ByteWidth = sizeof(Params);
        b.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
        requireOk(device->CreateBuffer(&b, nullptr, &constants), "Shader constants");

        bytes = params.width * params.height * 3 / (params.fullChroma ? 1 : 2);
        b.ByteWidth = bytes;
        b.BindFlags = D3D11_BIND_UNORDERED_ACCESS;
        requireOk(device->CreateBuffer(&b, nullptr, &output), "YUV buffer");
        D3D11_UNORDERED_ACCESS_VIEW_DESC uav{};
        uav.ViewDimension = D3D11_UAV_DIMENSION_BUFFER;
        uav.Format = DXGI_FORMAT_R8_UINT;
        uav.Buffer.NumElements = bytes;
        requireOk(device->CreateUnorderedAccessView(output.Get(), &uav, &target), "YUV view");
        b.BindFlags = 0;
        b.Usage = D3D11_USAGE_STAGING;
        b.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
        requireOk(device->CreateBuffer(&b, nullptr, &readback), "Readback");
        ctx->CSSetShader(program.Get(), nullptr, 0);
        ctx->CSSetConstantBuffers(0, 1, constants.GetAddressOf());
        ctx->CSSetSamplers(0, 1, sampler.GetAddressOf());
        ctx->CSSetUnorderedAccessViews(0, 1, target.GetAddressOf(), nullptr);
    }

    template<class Sink>
    void convert(ID3D11ShaderResourceView* desktop, ID3D11ShaderResourceView* pointer,
                 int left, int top, Sink sink) {
        settings.cursorX = left;
        settings.cursorY = top;
        settings.showCursor = pointer != nullptr;
        ctx->UpdateSubresource(constants.Get(), 0, nullptr, &settings, 0, 0);
        ID3D11ShaderResourceView* inputs[] = {desktop, pointer};
        ctx->CSSetShaderResources(0, 2, inputs);
        ctx->Dispatch((settings.width + 15) / 16, (settings.height + 15) / 16, 1);
        ID3D11ShaderResourceView* empty[] = {nullptr, nullptr};
        ctx->CSSetShaderResources(0, 2, empty);
        ctx->CopyResource(readback.Get(), output.Get());
        D3D11_MAPPED_SUBRESOURCE mapped{};
        requireOk(ctx->Map(readback.Get(), 0, D3D11_MAP_READ, 0, &mapped), "Read back SDR");
        sink(static_cast<const BYTE*>(mapped.pData), bytes);
        ctx->Unmap(readback.Get(), 0);
    }
};

// WARP runs the production shader on the Windows CI runner without opening
// a screen capture session. Use half-float scRGB levels 0, .5, 1, 2, 4, 8.
int selfTest(bool stream) {
    // A mouse update can occur alone or alongside a new desktop image.
    DXGI_OUTDUPL_FRAME_INFO update{};
    update.LastMouseUpdateTime.QuadPart = 1;
    for (UINT mask = 0; mask < 4; ++mask) {
        update.LastPresentTime.QuadPart = mask & 1;
        update.AccumulatedFrames = mask >> 1;
        if (HdrDesktop::hasDesktopImage(update) != (mask == 3))
            throw std::runtime_error("Incorrect DXGI pointer-only frame handling");
    }
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> ctx;
    requireOk(D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_WARP, nullptr, 0, nullptr, 0,
                                D3D11_SDK_VERSION, &device, nullptr, &ctx), "WARP");
    constexpr UINT w = 18, h = 6;
    constexpr std::uint16_t gray[] = {0, 0x3800, 0x3c00, 0x4000, 0x4400, 0x4800};
    std::array<std::uint16_t, w * h * 4> pixels{};
    for (UINT i = 0; i < w*h; i++) {
        const UINT band = (i % w) / 2;
        for (UINT c = 0; c < 3; c++) {
            pixels[4*i+c] = band < 6 ? gray[band] : band-6 == c ? 0x4000 : 0;
        }
        pixels[4*i+3] = 0x3c00;
    }
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = w;
    desc.Height = h;
    desc.MipLevels = desc.ArraySize = desc.SampleDesc.Count = 1;
    desc.Format = DXGI_FORMAT_R16G16B16A16_FLOAT;
    desc.Usage = D3D11_USAGE_IMMUTABLE;
    desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
    D3D11_SUBRESOURCE_DATA data{pixels.data(), w * 8, 0};
    ComPtr<ID3D11Texture2D> texture;
    ComPtr<ID3D11ShaderResourceView> view;
    requireOk(device->CreateTexture2D(&desc, &data, &texture), "Test scRGB frame");
    requireOk(device->CreateShaderResourceView(texture.Get(), nullptr, &view), "Test scRGB view");
    for (UINT full : {0u, 1u}) {
        Mapper mapper(device.Get(), ctx.Get(), Params{w,h,full,1,0.5f});
        std::vector<BYTE> frame;
        mapper.convert(view.Get(), nullptr, 0, 0, [&](const BYTE* p, UINT n){ frame.assign(p, p+n); });
        if (stream && !full) {
            HANDLE out = GetStdHandle(STD_OUTPUT_HANDLE);
            for (int i = 0; i < 8; ++i) {
                DWORD n = 0;
                if (!WriteFile(out, frame.data(), DWORD(frame.size()), &n, nullptr) || n != frame.size())
                    throw std::runtime_error("Test pipe write");
            }
        }
        const UINT stride = full ? 1 : 2;
        const UINT plane = w*h / (stride*stride);
        if (frame.size() != w*h + 2*plane) throw std::runtime_error("Wrong size");
        for (UINT y = 0; y < h; y++) {
            auto row = frame.data() + y*w;
            if (row[0] != 16 || row[10] >= 235 || row[6] < 205 || row[6] > 216)
                throw std::runtime_error("Incorrect SDR levels");
            for (int x = 2; x <= 10; x+=2) {
                if (row[x] <= row[x-2]) throw std::runtime_error("Highlights clipped");
            }
            const BYTE* u = frame.data() + w*h + (y/stride)*(w/stride);
            const BYTE* v = u + plane;
            if (u[0] != 128 || v[0] != 128 || v[12/stride] < 220 || u[16/stride] < 220 ||
                row[14] <= row[12] || row[12] <= row[16])
                throw std::runtime_error("Incorrect BT.709 color conversion");
        }
    }
    if (!stream) std::puts("scRGB to SDR WARP tests passed (4:2:0 and 4:4:4)");
    return 0;
}

int capture(const wchar_t* name, UINT width, UINT height, UINT fps, bool full,
            float white, bool drawMouse) {
    if (!width || !height || (width | height) % 2 || width > 7680 || height > 4320 ||
        fps < 15 || fps > 144 || !std::isfinite(white) || white < 40 || white > 10000)
        throw std::runtime_error("Invalid capture parameters");
    HANDLE out = GetStdHandle(STD_OUTPUT_HANDLE);
    if (GetFileType(out) != FILE_TYPE_PIPE) throw std::runtime_error("Expected video pipe");
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    HdrDesktop display(name, drawMouse);
    HdrCursor cursor(display.device());
    // Windows scRGB 1.0 represents 80 nits, independently of the SDR slider.
    Mapper mapper(display.device(), display.context(), Params{width,height,UINT(full),
                  UINT(display.rotation()),80.0f/white});
    using Clock = std::chrono::steady_clock;
    const auto period = std::chrono::nanoseconds(1000000000LL / fps);
    auto frame = display.acquire(2500);
    if (!frame) throw std::runtime_error("Timed out waiting for the first HDR desktop image");
    timeBeginPeriod(1);
    auto next = Clock::now();
    while (true) {
        int x = 0, y = 0;
        auto pointer = drawMouse && display.pointerVisible()
            ? cursor.update(display.desktopRect(), x, y) : nullptr;
        bool sent = true;
        mapper.convert(frame, pointer, x, y, [&](const BYTE* bytes, UINT size) {
            DWORD n = 0;
            sent = WriteFile(out, bytes, size, &n, nullptr) && n == size;
        });
        if (!sent) return 0; // FFmpeg stopped, including when a setting changes.
        next += period;
        std::this_thread::sleep_until(next);
        next = std::max(next, Clock::now());
        if (auto latest = display.acquire(0)) frame = latest;
    }
}
} // namespace

int wmain(int argc, wchar_t** argv) {
    try {
        if (argc == 2 && std::wstring(argv[1]) == L"--self-test") return selfTest(false);
        if (argc == 2 && std::wstring(argv[1]) == L"--test-stream") return selfTest(true);
        if (argc != 9 || std::wstring(argv[1]) != L"--capture") return 2;
        return capture(argv[2], std::stoul(argv[3]), std::stoul(argv[4]), std::stoul(argv[5]),
                       std::wstring(argv[6]) == L"444", std::stof(argv[7]), std::wstring(argv[8]) == L"1");
    } catch (const std::exception& ex) {
        std::fprintf(stderr, "HDR capture: %s\n", ex.what());
        return 1;
    }
}
