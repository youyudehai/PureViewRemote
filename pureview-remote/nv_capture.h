#pragma once
// One D3D11 device, owned by the capture thread. No desktop pixels are read
// into system memory. Only the self-test uses staging textures for readback.
#include <windows.h>
#include <d3d11.h>
#include <d3dcompiler.h>
#include <wrl/client.h>
#include <array>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <memory>
#include <stdexcept>
#include <string>
#include "hdr_desktop.h"
#include "hdr_tonemap.h"

namespace pv {
using Microsoft::WRL::ComPtr;
using Clock = std::chrono::steady_clock;

inline void check(HRESULT hr, const char* what) {
    if (FAILED(hr)) {
        std::fprintf(stderr, "D3D11 error 0x%08lx\n", static_cast<unsigned long>(hr));
        throw std::runtime_error(what);
    }
}

inline ComPtr<ID3D11Texture2D> texture(ID3D11Device* gpu, UINT w, UINT h, DXGI_FORMAT format,
                                       UINT bindings, const D3D11_SUBRESOURCE_DATA* init = nullptr) {
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = w;
    desc.Height = h;
    desc.MipLevels = desc.ArraySize = desc.SampleDesc.Count = 1;
    desc.Format = format;
    desc.Usage = D3D11_USAGE_DEFAULT;
    desc.BindFlags = bindings;
    ComPtr<ID3D11Texture2D> result;
    check(gpu->CreateTexture2D(&desc, init, &result), "CreateTexture2D");
    return result;
}

class Desktop {
    std::unique_ptr<HdrDesktop> hdr_;
    ComPtr<IDXGIFactory1> factory_;
    ComPtr<IDXGIOutputDuplication> duplication_;
    ComPtr<ID3D11Texture2D> copy_;
    UINT width_ = 0, height_ = 0;

    void open(IDXGIAdapter1* adapter, const ComPtr<IDXGIOutput>& output) {
        const D3D_FEATURE_LEVEL level = D3D_FEATURE_LEVEL_11_0;
        check(D3D11CreateDevice(adapter, D3D_DRIVER_TYPE_UNKNOWN, nullptr, D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                                &level, 1, D3D11_SDK_VERSION, &gpu, nullptr, &context), "D3D11CreateDevice");
        ComPtr<IDXGIOutput1> display;
        check(output.As(&display), "IDXGIOutput1");
        // No HDR conversion requested. DuplicateOutput supplies 8-bit BGRA
        // even on an HDR display. Check the actual surface again every frame.
        check(display->DuplicateOutput(gpu.Get(), &duplication_), "DuplicateOutput");
        DXGI_OUTDUPL_DESC desc{};
        duplication_->GetDesc(&desc);
        if ((desc.Rotation != DXGI_MODE_ROTATION_IDENTITY && desc.Rotation != DXGI_MODE_ROTATION_UNSPECIFIED)
            || desc.ModeDesc.Format != DXGI_FORMAT_B8G8R8A8_UNORM)
            throw std::runtime_error("Unsupported desktop rotation or format");
        width_ = desc.ModeDesc.Width;
        height_ = desc.ModeDesc.Height;
        copy_ = texture(gpu.Get(), width_, height_, DXGI_FORMAT_B8G8R8A8_UNORM, D3D11_BIND_SHADER_RESOURCE);
        check(gpu->CreateShaderResourceView(copy_.Get(), nullptr, &image), "CreateShaderResourceView");
    }

public:
    ComPtr<ID3D11Device> gpu;
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11ShaderResourceView> image;

    Desktop(const wchar_t* name, bool hdr) {
        SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        if (hdr) {
            // HdrDesktop negotiates FP16 with DuplicateOutput1 and checks the
            // actual texture format before each copy. Never reinterpret BGRA.
            hdr_ = std::make_unique<HdrDesktop>(name, false);
            gpu = hdr_->device();
            context = hdr_->context();
            ComPtr<IDXGIDevice> dxgi;
            ComPtr<IDXGIAdapter> adapter;
            DXGI_ADAPTER_DESC desc{};
            check(gpu.As(&dxgi), "Query HDR device");
            check(dxgi->GetAdapter(&adapter), "Get HDR adapter");
            check(adapter->GetDesc(&desc), "Get HDR adapter description");
            if (desc.VendorId != 0x10DE)
                throw std::runtime_error("HDR display is not on an NVIDIA adapter");
            return;
        }
        check(CreateDXGIFactory1(IID_PPV_ARGS(factory_.GetAddressOf())), "CreateDXGIFactory1");
        for (UINT a = 0; ; ++a) {
            ComPtr<IDXGIAdapter1> adapter;
            HRESULT hr = factory_->EnumAdapters1(a, &adapter);
            if (hr == DXGI_ERROR_NOT_FOUND) break;
            check(hr, "EnumAdapters1");
            DXGI_ADAPTER_DESC1 adapterDesc{};
            check(adapter->GetDesc1(&adapterDesc), "GetDesc1");
            if (adapterDesc.VendorId != 0x10DE) continue;
            for (UINT n = 0; ; ++n) {
                ComPtr<IDXGIOutput> output;
                hr = adapter->EnumOutputs(n, &output);
                if (hr == DXGI_ERROR_NOT_FOUND) break;
                check(hr, "EnumOutputs");
                DXGI_OUTPUT_DESC desc{};
                check(output->GetDesc(&desc), "GetDesc");
                if (desc.AttachedToDesktop &&
                    CompareStringOrdinal(desc.DeviceName, -1, name, -1, TRUE) == CSTR_EQUAL) {
                    open(adapter.Get(), output);
                    return;
                }
            }
        }
        throw std::runtime_error("Selected display is not on an NVIDIA adapter");
    }

    DXGI_MODE_ROTATION rotation() const noexcept {
        return hdr_ ? hdr_->rotation() : DXGI_MODE_ROTATION_IDENTITY;
    }

    bool update(UINT waitMs) {
        if (hdr_) {
            auto* view = hdr_->acquire(waitMs);
            if (!view) return false;
            image = view;
            return true;
        }
        if (!factory_->IsCurrent()) throw std::runtime_error("Display topology changed");
        DXGI_OUTDUPL_FRAME_INFO info{};
        ComPtr<IDXGIResource> resource;
        HRESULT hr = duplication_->AcquireNextFrame(waitMs, &info, &resource);
        if (hr == DXGI_ERROR_WAIT_TIMEOUT) return false;
        check(hr, "AcquireNextFrame");
        // Always release the acquired frame, including on format errors. A
        // cursor-only update can have undefined desktop pixels. Ignore it.
        struct Lease {
            IDXGIOutputDuplication* owner;
            ~Lease() { owner->ReleaseFrame(); }
        } release{duplication_.Get()};
        if (!info.LastPresentTime.QuadPart || !info.AccumulatedFrames) return false;
        if (!resource) throw std::runtime_error("No desktop texture");
        ComPtr<ID3D11Texture2D> source;
        check(resource.As(&source), "Desktop texture");
        D3D11_TEXTURE2D_DESC desc{};
        source->GetDesc(&desc);
        if (desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM || desc.Width != width_ ||
            desc.Height != height_ || desc.MipLevels != 1 || desc.ArraySize != 1 ||
            desc.SampleDesc.Count != 1) throw std::runtime_error("Desktop geometry changed");
        context->CopyResource(copy_.Get(), source.Get());
        return true;
    }
};

// Two render-target views of the same NV12 texture. Linear filtering handles
// scaling, and sampling at the center of a chroma block averages its four
// source texels at native resolution. The encoder signals BT.709 studio range.
inline const std::string videoShader = std::string(kHdrToneMap) + R"HLSL(
cbuffer HDRSettings : register(b0) {
    float whiteScale;
    uint rotation;
};
Texture2D<float4> desktop : register(t0);
SamplerState linearFilter : register(s0);
struct Vertex { float4 pos : SV_Position; float2 uv : TEXCOORD0; };
Vertex vsMain(uint id : SV_VertexID) {
    Vertex v;
    v.uv = float2((id << 1) & 2, id & 2);
    v.pos = float4(2 * v.uv.x - 1, 1 - 2 * v.uv.y, 0, 1);
    return v;
}
float luma709(float3 rgb) {
    return dot(rgb, float3(.2126, .7152, .0722));
}
float2 chroma709(float3 rgb, float y) {
    float2 cbcr = (rgb.br - y) / float2(1.8556, 1.5748);
    return (128.0 + 224.0 * cbcr) / 255.0;
}
float yMain(Vertex v) : SV_Target {
    float3 rgb = desktop.SampleLevel(linearFilter, v.uv, 0).rgb;
    return (16.0 + 219.0 * luma709(rgb)) / 255.0;
}
float2 uvMain(Vertex v) : SV_Target {
    float3 rgb = desktop.SampleLevel(linearFilter, v.uv, 0).rgb;
    return chroma709(rgb, luma709(rgb));
}

// HDR scaling is in linear light. Average chroma after the nonlinear curve,
// just like the planar HDR backend. A second render target saves a second
// tone map of every 4K pixel, without binding both NV12 planes at once.
struct MappedPixel { float y : SV_Target0; float2 cbcr : SV_Target1; };
MappedPixel hdrMain(Vertex v) {
    float2 uv = desktopUV(v.uv, rotation);
    float3 rgb = saturate(toneMapScRGB(desktop.SampleLevel(linearFilter, uv, 0).rgb, whiteScale));
    float y = luma709(rgb);
    MappedPixel result;
    result.y = (16.0 + 219.0 * y) / 255.0;
    result.cbcr = chroma709(rgb, y);
    return result;
}
float2 hdrUV(Vertex v) : SV_Target {
    // Here t0 is the mapped chroma plane, exactly twice the viewport size.
    return desktop.SampleLevel(linearFilter, v.uv, 0).rg;
}
)HLSL";

class Converter {
    ComPtr<ID3D11VertexShader> vertex_;
    ComPtr<ID3D11PixelShader> shader_[2];
    ComPtr<ID3D11SamplerState> filter_;
    ComPtr<ID3D11RenderTargetView> planes_[2];
    ComPtr<ID3D11Buffer> settings_;
    ComPtr<ID3D11RenderTargetView> chromaTarget_;
    ComPtr<ID3D11ShaderResourceView> chroma_;
    UINT width_, height_;

    static ComPtr<ID3DBlob> compile(const char* entry, const char* target) {
        ComPtr<ID3DBlob> blob, errors;
        auto hr = D3DCompile(videoShader.data(), videoShader.size(), "NV12", nullptr, nullptr, entry, target,
                             D3DCOMPILE_OPTIMIZATION_LEVEL3, 0, &blob, &errors);
        if (FAILED(hr) && errors) std::fprintf(stderr, "%s\n", static_cast<char*>(errors->GetBufferPointer()));
        check(hr, "Compile NV12 shader");
        return blob;
    }

public:
    Converter(ID3D11Device* gpu, UINT w, UINT h, ID3D11Texture2D* y, ID3D11Texture2D* uv,
              UINT whiteMilliNits = 0, DXGI_MODE_ROTATION rotation = DXGI_MODE_ROTATION_IDENTITY)
        : width_(w), height_(h) {
        if (whiteMilliNits) {
            struct Settings { float scale; UINT rotation, pad[2]; };
            const Settings values{80000.f / whiteMilliNits, UINT(rotation), {}};
            D3D11_SUBRESOURCE_DATA initial{&values, 0, 0};
            D3D11_BUFFER_DESC desc{};
            desc.ByteWidth = sizeof(Settings);
            desc.Usage = D3D11_USAGE_IMMUTABLE;
            desc.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
            check(gpu->CreateBuffer(&desc, &initial, &settings_), "HDR white level");
            auto chroma = texture(gpu, w, h, DXGI_FORMAT_R16G16_FLOAT,
                                  D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE);
            check(gpu->CreateRenderTargetView(chroma.Get(), nullptr, &chromaTarget_), "HDR chroma target");
            check(gpu->CreateShaderResourceView(chroma.Get(), nullptr, &chroma_), "HDR chroma view");
        }
        auto vs = compile("vsMain", "vs_5_0");
        check(gpu->CreateVertexShader(vs->GetBufferPointer(), vs->GetBufferSize(), nullptr, &vertex_),
              "CreateVertexShader");
        for (int i = 0; i < 2; i++) {
            const char* entry = whiteMilliNits ? (i ? "hdrUV" : "hdrMain") : (i ? "uvMain" : "yMain");
            auto ps = compile(entry, "ps_5_0");
            check(gpu->CreatePixelShader(ps->GetBufferPointer(), ps->GetBufferSize(), nullptr, &shader_[i]),
                  "CreatePixelShader");
            D3D11_RENDER_TARGET_VIEW_DESC desc{};
            desc.ViewDimension = D3D11_RTV_DIMENSION_TEXTURE2D;
            desc.Format = i ? DXGI_FORMAT_R8G8_UNORM : DXGI_FORMAT_R8_UNORM;
            check(gpu->CreateRenderTargetView(i ? uv : y, &desc, &planes_[i]), "NV12 plane render target");
        }
        D3D11_SAMPLER_DESC sm{};
        sm.Filter = D3D11_FILTER_MIN_MAG_LINEAR_MIP_POINT;
        sm.AddressU = sm.AddressV = sm.AddressW = D3D11_TEXTURE_ADDRESS_CLAMP;
        sm.MaxAnisotropy = 1;
        sm.ComparisonFunc = D3D11_COMPARISON_NEVER;
        check(gpu->CreateSamplerState(&sm, &filter_), "CreateSamplerState");
    }

    void draw(ID3D11DeviceContext* ctx, ID3D11ShaderResourceView* desktop) {
        ctx->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
        ctx->VSSetShader(vertex_.Get(), nullptr, 0);
        ctx->PSSetSamplers(0, 1, filter_.GetAddressOf());
        ctx->PSSetConstantBuffers(0, 1, settings_.GetAddressOf());
        ctx->PSSetShaderResources(0, 1, &desktop);
        for (int i = 0; i < 2; ++i) {
            D3D11_VIEWPORT vp{0.f, 0.f, float(width_ >> i), float(height_ >> i), 0.f, 1.f};
            ctx->RSSetViewports(1, &vp);
            ID3D11RenderTargetView* targets[]{planes_[i].Get(), chromaTarget_.Get()};
            ctx->OMSetRenderTargets(!i && chromaTarget_ ? 2 : 1, targets, nullptr);
            if (i && chroma_) ctx->PSSetShaderResources(0, 1, chroma_.GetAddressOf());
            ctx->PSSetShader(shader_[i].Get(), nullptr, 0);
            ctx->Draw(3, 0);
        }
        ctx->OMSetRenderTargets(0, nullptr, nullptr);
        ID3D11ShaderResourceView* clear = nullptr;
        ctx->PSSetShaderResources(0, 1, &clear);
        ctx->Flush();
    }
};
} // namespace pv
