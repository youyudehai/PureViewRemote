// PureView SDR host for Windows native viewers. One process per encoder
// session, with binary stdout and a small control protocol on stdin.
#include "nv_session.h"
#include <algorithm>
#include <cstring>
#include <string_view>
#include <thread>
#include <mmsystem.h>

namespace {
using namespace pv;

template<class Char>
UINT number(std::basic_string_view<Char> value, UINT lo, UINT hi) {
    if (value.empty() || value.size() > (hi > 99999 ? 8u : 5u)) throw std::runtime_error("Invalid number");
    UINT result = 0;
    for (Char digit : value) {
        if (digit < '0' || digit > '9') throw std::runtime_error("Invalid digit");
        result = result * 10 + digit - '0';
    }
    if (result < lo || result > hi) throw std::runtime_error("Number out of range");
    return result;
}

Options parse(int argc, const wchar_t* const* argv) {
    // The helper is never passed an arbitrary path, command, node or credential.
    constexpr std::wstring_view keys[] = {L"--device", L"--width", L"--height", L"--fps",
                                          L"--mbps", L"--codec", L"--preset", L"--gop"};
    if (argc < 17 || argc > 20) throw std::runtime_error("Invalid argument count");
    for (int i = 0; i < 8; ++i) {
        if (keys[i] != argv[1 + 2*i]) throw std::runtime_error("Invalid argument");
    }
    constexpr std::wstring_view prefix = L"\\\\.\\DISPLAY";
    std::wstring_view device(argv[2]);
    if (device.substr(0, prefix.size()) != prefix) throw std::runtime_error("Invalid monitor");
    number(device.substr(prefix.size()), 1, 99999);
    Options result{};
    result.device = argv[2];
    result.width = number<wchar_t>(argv[4], 320, 7680);
    result.height = number<wchar_t>(argv[6], 240, 4320);
    if ((result.width | result.height) & 1) throw std::runtime_error("NV12 requires even dimensions");
    result.fps = number<wchar_t>(argv[8], 15, 144);
    result.mbps = number<wchar_t>(argv[10], 2, 120);
    std::wstring_view codec(argv[12]), preset(argv[14]);
    if (codec != L"h264" && codec != L"hevc") throw std::runtime_error("Invalid codec");
    result.hevc = codec == L"hevc";
    if (preset == L"ull") result.preset = NV_ENC_PRESET_P1_GUID;
    else if (preset == L"balanced") result.preset = NV_ENC_PRESET_P3_GUID;
    else if (preset == L"hq") result.preset = NV_ENC_PRESET_P5_GUID;
    else throw std::runtime_error("Invalid preset");
    result.gop = number<wchar_t>(argv[16], result.fps, 10 * result.fps);
    int next = 17;
    if (argc == 18 || argc == 20) {
        if (std::wstring_view(argv[next++]) != L"--office" || !result.hevc || preset != L"hq" ||
            result.width * result.height < 3200u * 1800u)
            throw std::runtime_error("Invalid office profile");
        result.office = true;
    }
    if (next < argc) {
        if (std::wstring_view(argv[next]) != L"--hdr-white") throw std::runtime_error("Invalid HDR option");
        result.hdrWhiteMilliNits = number<wchar_t>(argv[next + 1], 40000, 10000000);
    }
    return result;
}

class Commands {
    std::string partial_;
public:
    bool idr = false;
    template<class Changed>
    bool consume(std::string_view bytes, Changed setRate) {
        for (char c : bytes) {
            if (c != '\n') {
                if (partial_.size() >= 12) throw std::runtime_error("Oversized command");
                partial_.push_back(c);
                continue;
            }
            if (partial_ == "quit") return false;
            if (partial_ == "idr") idr = true;
            else if (partial_.compare(0, 5, "rate ") == 0)
                setRate(number(std::string_view(partial_).substr(5), 2, 120));
            else throw std::runtime_error("Invalid command");
            partial_.clear();
        }
        return true;
    }

    bool poll(HANDLE pipe, NvSession& encoder) {
        DWORD pending = 0, received = 0;
        if (!PeekNamedPipe(pipe, nullptr, 0, nullptr, &pending, nullptr)) return false;
        if (!pending) return true;
        char bytes[256];
        if (!ReadFile(pipe, bytes, std::min<DWORD>(pending, sizeof(bytes)), &received, nullptr) || !received)
            return false;
        return consume(std::string_view(bytes, received), [&](UINT mbps) {
            const bool accepted = encoder.rate(mbps);
            std::fprintf(stderr, "%s %u\n", accepted ? "rate" : "rate_failed", mbps);
            std::fflush(stderr);
        });
    }
};

#pragma pack(push, 1)
struct FrameHeader {
    char magic[4];
    uint32_t size;
    uint64_t timestampUs;
    uint32_t key;
};
#pragma pack(pop)
static_assert(sizeof(FrameHeader) == 20 && sizeof(void*) == 8, "Expected Win64 <4sIQI");

struct PipeWriter {
    HANDLE output;
    bool operator()(const void* data, uint32_t size, uint64_t stamp, bool isIdr) const noexcept {
        if (!data || size <= 4 || size > 16u * 1024 * 1024) return false;
        FrameHeader header{{'P','V','N','1'}, size, stamp, uint32_t(isIdr)};
        DWORD written = 0;
        return WriteFile(output, &header, sizeof(header), &written, nullptr) && written == sizeof(header)
            && WriteFile(output, data, size, &written, nullptr) && written == size;
    }
};

int capture(const Options& opts) {
    HANDLE control = GetStdHandle(STD_INPUT_HANDLE);
    PipeWriter write{GetStdHandle(STD_OUTPUT_HANDLE)};
    if (GetFileType(control) != FILE_TYPE_PIPE || GetFileType(write.output) != FILE_TYPE_PIPE)
        throw std::runtime_error("Expected host pipes");

    Desktop display(opts.device.c_str(), opts.hdrWhiteMilliNits != 0);
    auto pixels = texture(display.gpu.Get(), opts.width, opts.height, DXGI_FORMAT_NV12, D3D11_BIND_RENDER_TARGET);
    Converter converter(display.gpu.Get(), opts.width, opts.height, pixels.Get(), pixels.Get(),
                        opts.hdrWhiteMilliNits, display.rotation());
    NvSession encoder;
    encoder.open(opts, display.gpu.Get(), pixels.Get());
    Commands commands;
    auto deadline = Clock::now() + std::chrono::milliseconds(1400);
    while (!display.update(50)) {
        if (!commands.poll(control, encoder)) return 0;
        if (Clock::now() >= deadline) throw std::runtime_error("No initial desktop frame");
    }

    struct Timer {
        Timer() { timeBeginPeriod(1); }
        ~Timer() { timeEndPeriod(1); }
    } timer;
    const auto period = std::chrono::nanoseconds(1000000000LL / opts.fps);
    const auto start = Clock::now();
    auto next = start;
    bool first = true;
    for (;;) {
        if (!commands.poll(control, encoder)) return 0;
        // Reuse the converted image for a static desktop. Keep output paced
        // so the decoder gets regular IDRs and the viewer sees a live stream.
        const bool fresh = first || display.update(0);
        const auto now = Clock::now();
        if (fresh) converter.draw(display.context.Get(), display.image.Get());
        const auto pts = std::chrono::duration_cast<std::chrono::microseconds>(now - start).count();
        if (!encoder.encode(first ? 0 : pts, commands.idr, write)) return 0;
        commands.idr = first = false;
        next += period;
        // Skip missed capture times. Never emit a burst to catch up.
        next = std::max(next, Clock::now());
        std::this_thread::sleep_until(next);
    }
}

// WARP is not required to expose multi-plane NV12 surfaces. Exercise exactly
// the same shader and viewport code with two independently readable targets.
void testShader() {
    ComPtr<ID3D11Device> gpu;
    ComPtr<ID3D11DeviceContext> context;
    check(D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_WARP, nullptr, 0, nullptr, 0,
                            D3D11_SDK_VERSION, &gpu, nullptr, &context), "WARP");
    constexpr uint32_t bands[] = {0xff000000u, 0xffffffffu, 0xffff0000u, 0xff0000ffu};
    std::array<uint32_t, 16 * 4> source{};
    for (size_t i = 0; i < source.size(); i++) source[i] = bands[(i % 16) / 4];
    D3D11_SUBRESOURCE_DATA initial{source.data(), 64, 0};
    auto desktop = texture(gpu.Get(), 16, 4, DXGI_FORMAT_B8G8R8A8_UNORM, D3D11_BIND_SHADER_RESOURCE, &initial);
    ComPtr<ID3D11ShaderResourceView> image;
    check(gpu->CreateShaderResourceView(desktop.Get(), nullptr, &image), "Synthetic SRV");

    auto y = texture(gpu.Get(), 8, 2, DXGI_FORMAT_R8_UNORM, D3D11_BIND_RENDER_TARGET);
    auto uv = texture(gpu.Get(), 4, 1, DXGI_FORMAT_R8G8_UNORM, D3D11_BIND_RENDER_TARGET);
    Converter converter(gpu.Get(), 8, 2, y.Get(), uv.Get());
    converter.draw(context.Get(), image.Get());
    auto verify = [&](ID3D11Texture2D* frame, std::array<int, 8> expected) {
        D3D11_TEXTURE2D_DESC desc{};
        frame->GetDesc(&desc);
        desc.Usage = D3D11_USAGE_STAGING;
        desc.BindFlags = 0;
        desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
        ComPtr<ID3D11Texture2D> readback;
        check(gpu->CreateTexture2D(&desc, nullptr, &readback), "Readback");
        context->CopyResource(readback.Get(), frame);
        D3D11_MAPPED_SUBRESOURCE data{};
        check(context->Map(readback.Get(), 0, D3D11_MAP_READ, 0, &data), "Map test frame");
        bool correct = true;
        for (UINT row = 0; row < desc.Height; ++row) {
            const BYTE* p = static_cast<const BYTE*>(data.pData) + row * data.RowPitch;
            for (size_t i = 0; i < expected.size(); ++i)
                correct &= std::abs(int(p[i]) - expected[i]) <= 1;
        }
        context->Unmap(readback.Get(), 0);
        if (!correct) throw std::runtime_error("Incorrect NV12 levels or color matrix");
    };
    verify(y.Get(), {16,16,235,235,63,63,32,32});
    verify(uv.Get(), {128,128,128,128,102,240,240,118});
    // Synthetic FP16 scRGB desktop at twice the target dimensions. Each pair
    // of columns is one output pixel. The last CbCr sample below mixes two
    // different colors and tests subsampling *after* nonlinear tone mapping.
    using Pixel = std::array<uint16_t, 4>;
    constexpr uint16_t one = 0x3c00, two = 0x4000, eight = 0x4800;
    constexpr Pixel black{0,0,0,one}, mid{one,one,one,one}, bright{two,two,two,one},
                    peak{eight,eight,eight,one}, red{two,0,0,one}, blue{0,0,two,one},
                    green{0,two,0,one}, negative{0xb800,one,0x3800,one}; // -.5, 1, .5
    auto hdrImage = [&](std::array<Pixel, 8> pixels) {
        std::array<Pixel, 16 * 4> data{};
        for (size_t i = 0; i < data.size(); ++i) data[i] = pixels[(i % 16) / 2];
        D3D11_SUBRESOURCE_DATA init{data.data(), 16 * sizeof(Pixel), 0};
        auto source = texture(gpu.Get(), 16, 4, DXGI_FORMAT_R16G16B16A16_FLOAT,
                              D3D11_BIND_SHADER_RESOURCE, &init);
        ComPtr<ID3D11ShaderResourceView> view;
        check(gpu->CreateShaderResourceView(source.Get(), nullptr, &view), "Synthetic FP16 view");
        return view;
    };
    auto gray = hdrImage({black,black,mid,mid,bright,bright,peak,peak});
    Converter hdr(gpu.Get(), 8, 2, y.Get(), uv.Get(), 160000);
    hdr.draw(context.Get(), gray.Get());
    verify(y.Get(), {16,16,171,171,212,212,230,230});
    verify(uv.Get(), {128,128,128,128,128,128,128,128});
    Converter reference(gpu.Get(), 8, 2, y.Get(), uv.Get(), 80000, DXGI_MODE_ROTATION_ROTATE180);
    reference.draw(context.Get(), gray.Get());
    verify(y.Get(), {233,233,225,225,212,212,16,16});
    auto colors = hdrImage({red,red,blue,blue,negative,negative,red,green});
    hdr.draw(context.Get(), colors.Get());
    verify(y.Get(), {58,58,30,30,126,126,58,156});
    verify(uv.Get(), {105,228,228,119,131,57,78,133});
    // Rebinding the original SDR converter must not inherit HDR settings.
    converter.draw(context.Get(), image.Get());
    verify(y.Get(), {16,16,235,235,63,63,32,32});
    verify(uv.Get(), {128,128,128,128,102,240,240,118});
}

void testOptions() {
    const wchar_t* args[]{L"nv_encode", L"--device", L"\\\\.\\DISPLAY1", L"--width", L"3840",
                          L"--height", L"2160", L"--fps", L"60", L"--mbps", L"15", L"--codec",
                          L"hevc", L"--preset", L"ull", L"--gop", L"60", L"--hdr-white", L"203375", L""};
    if (parse(17, args).hdrWhiteMilliNits || parse(19, args).hdrWhiteMilliNits != 203375)
        throw std::runtime_error("Unexpected HDR mode or white level");
    auto reject = [&](int argc) {
        try { parse(argc, args); }
        catch (const std::runtime_error&) { return; }
        throw std::runtime_error("Invalid NVENC option accepted");
    };
    reject(18);
    reject(20);
    for (auto value : {L"", L"0", L"-80000", L"80.00", L"39999", L"10000001", L"4295007296"}) {
        args[18] = value;
        reject(19);
    }
    for (auto value : {L"40000", L"10000000"}) {
        args[18] = value;
        parse(19, args);
    }
    args[17] = L"--other";
    reject(19);
    args[17] = L"--office";
    args[18] = L"--hdr-white";
    args[19] = L"203375";
    reject(18); // ULL
    args[14] = L"hq";
    args[16] = L"120";
    reject(19); // truncated HDR option
    const auto sdr = parse(18, args), hdr = parse(20, args);
    if (!sdr.office || !hdr.office || sdr.hdrWhiteMilliNits || hdr.hdrWhiteMilliNits != 203375 ||
        sdr.gop != 120 || hdr.gop != 120 || parse(17, args).office)
        throw std::runtime_error("Unexpected office profile");
    args[12] = L"h264";
    reject(20);
    args[12] = L"hevc";
    args[4] = L"1920";
    reject(18);
}

// Exercise the actual initialization/reconfiguration code with a local driver
// table. The build's --self-test runs without NVIDIA hardware or a desktop.
void testQuality() {
    struct Probe {
        int modes;
        bool reject;
        bool office;
        int opened = 0, closed = 0, enhanced = 0, rates = 0;
    };
    NV_ENCODE_API_FUNCTION_LIST api{};
    api.nvEncOpenEncodeSessionEx = [](NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS* params, void** session) {
        auto& p = *static_cast<Probe*>(params->device);
        if (*session || p.opened != p.closed) return NV_ENC_ERR_INVALID_CALL;
        ++p.opened;
        *session = &p;
        return NV_ENC_SUCCESS;
    };
    api.nvEncDestroyEncoder = [](void* session) {
        ++static_cast<Probe*>(session)->closed;
        return NV_ENC_SUCCESS;
    };
    api.nvEncGetEncodeCaps = [](void* session, GUID, NV_ENC_CAPS_PARAM* cap, int* value) {
        if (cap->capsToQuery == NV_ENC_CAPS_SUPPORT_DYN_BITRATE_CHANGE) *value = 1;
        else if (cap->capsToQuery == NV_ENC_CAPS_SUPPORTED_RATECONTROL_MODES) {
            *value = static_cast<Probe*>(session)->modes;
            if (*value < 0) return NV_ENC_ERR_UNSUPPORTED_PARAM;
        }
        else return NV_ENC_ERR_INVALID_PARAM;
        return NV_ENC_SUCCESS;
    };
    api.nvEncGetEncodePresetConfigEx = [](void* session, GUID, GUID, NV_ENC_TUNING_INFO, NV_ENC_PRESET_CONFIG* preset) {
        preset->presetCfg.frameIntervalP = 4;
        preset->presetCfg.rcParams.enableLookahead = 1;
        preset->presetCfg.rcParams.lookaheadDepth = 16;
        if (static_cast<Probe*>(session)->office) {
            preset->presetCfg.rcParams.enableAQ = preset->presetCfg.rcParams.enableTemporalAQ = 1;
            preset->presetCfg.rcParams.aqStrength = 8;
        }
        return NV_ENC_SUCCESS;
    };
    api.nvEncInitializeEncoder = [](void* session, NV_ENC_INITIALIZE_PARAMS* init) {
        auto& p = *static_cast<Probe*>(session);
        if (init->encodeConfig->rcParams.multiPass == NV_ENC_TWO_PASS_QUARTER_RESOLUTION) {
            ++p.enhanced;
            if (p.reject) {
                init->frameRateNum = 0; // Failed state must not leak into the retry.
                return NV_ENC_ERR_UNSUPPORTED_PARAM;
            }
        }
        return NV_ENC_SUCCESS;
    };
    api.nvEncReconfigureEncoder = [](void* session, NV_ENC_RECONFIGURE_PARAMS* change) {
        if (change->forceIDR || change->resetEncoder) return NV_ENC_ERR_INVALID_CALL;
        return ++static_cast<Probe*>(session)->rates == 1 ? NV_ENC_ERR_UNSUPPORTED_PARAM : NV_ENC_SUCCESS;
    };
    for (bool hevc : {false, true}) {
        auto checkPreset = [&](GUID preset, int modes, bool reject, bool enhanced, bool office = false) {
            Probe p{modes, reject, office};
            Options opts{L"", 3840, 2160, 60, 10, office ? 120u : 60u, hevc, preset, 0, office};
            NV_ENC_INITIALIZE_PARAMS init{};
            init.encodeGUID = hevc ? NV_ENC_CODEC_HEVC_GUID : NV_ENC_CODEC_H264_GUID;
            init.presetGUID = opts.preset;
            init.frameRateNum = opts.fps;
            NV_ENC_CONFIG cfg{};
            void* session = nullptr;
            initializeEncoder(api, &p, opts, session, init, cfg);
            const auto& rc = cfg.rcParams;
            if (session != &p || init.encodeConfig != &cfg || init.frameRateNum != opts.fps ||
                p.opened != 1 + int(reject) || p.closed != int(reject) || p.enhanced != int(enhanced || reject))
                throw std::runtime_error("Incorrect NVENC initialization or fallback");
            if (reconfigureRate(api, session, init, cfg, 24) || rc.averageBitRate != 10000000 ||
                rc.vbvBufferSize != 333333 || !reconfigureRate(api, session, init, cfg, 10) || p.rates != 1 ||
                !reconfigureRate(api, session, init, cfg, 12) || rc.averageBitRate != 12000000)
                throw std::runtime_error("NVENC rate change did not preserve the last accepted rate");
            const bool spatial = enhanced && !office;
            const UINT idrPeriod = hevc ? cfg.encodeCodecConfig.hevcConfig.idrPeriod
                                        : cfg.encodeCodecConfig.h264Config.idrPeriod;
            if (rc.maxBitRate != rc.averageBitRate || rc.rateControlMode != NV_ENC_PARAMS_RC_CBR ||
                rc.vbvBufferSize != 400000 || rc.vbvInitialDelay != rc.vbvBufferSize ||
                cfg.frameIntervalP != 1 || cfg.gopLength != opts.gop || idrPeriod != opts.gop || !rc.zeroReorderDelay ||
                rc.enableLookahead || rc.enableExtLookahead || rc.lookaheadDepth || rc.enableTemporalAQ ||
                bool(rc.enableAQ) != spatial || rc.aqStrength != (spatial ? 4u : 0u) ||
                rc.multiPass != (enhanced ? NV_ENC_TWO_PASS_QUARTER_RESOLUTION : NV_ENC_MULTI_PASS_DISABLED))
                throw std::runtime_error("Incorrect low-latency NVENC quality profile");
        };
        constexpr int modes = NV_ENC_PARAMS_RC_CBR | NV_ENC_PARAMS_RC_VBR;
        checkPreset(NV_ENC_PRESET_P1_GUID, modes, false, false);
        checkPreset(NV_ENC_PRESET_P3_GUID, modes, false, false);
        checkPreset(NV_ENC_PRESET_P5_GUID, modes, false, true);
        checkPreset(NV_ENC_PRESET_P5_GUID, NV_ENC_PARAMS_RC_VBR, false, false);
        checkPreset(NV_ENC_PRESET_P5_GUID, -1, false, false);
        checkPreset(NV_ENC_PRESET_P5_GUID, modes, true, false);
        if (hevc) {
            checkPreset(NV_ENC_PRESET_P5_GUID, modes, false, true, true);
            checkPreset(NV_ENC_PRESET_P5_GUID, modes, true, false, true);
            checkPreset(NV_ENC_PRESET_P5_GUID, -1, false, false, true);
        }
    }
}

void testControl() {
    for (bool hevc : {false, true}) {
        Options opts{L"", 3840, 2160, 60, 10, 60, hevc, NV_ENC_PRESET_P1_GUID};
        NV_ENC_CONFIG cfg{};
        configure(cfg, opts);
        Commands commands;
        auto set = [&](UINT rate){ setBitrate(cfg, rate, opts.fps); };
        if (!commands.consume("rate 1", set) || cfg.rcParams.averageBitRate != 10000000 ||
            !commands.consume("2\nidr\n", set) || cfg.rcParams.averageBitRate != 12000000 ||
            !commands.idr || cfg.gopLength != 60 || cfg.frameIntervalP != 1 ||
            cfg.rcParams.enableLookahead || commands.consume("quit\n", set) ||
            !(hevc ? cfg.encodeCodecConfig.hevcConfig.repeatSPSPPS :
                     cfg.encodeCodecConfig.h264Config.repeatSPSPPS))
            throw std::runtime_error("Invalid low-latency encoder configuration");
        for (auto text : {"rate -2\n", "rate 999\n", "rate 8abc\n", "read\n", "0123456789012"}) {
            bool rejected = false;
            try { Commands{}.consume(text, set); }
            catch (const std::runtime_error&) { rejected = true; }
            if (!rejected) throw std::runtime_error("Invalid command accepted");
        }
    }

    HANDLE in = nullptr, out = nullptr;
    if (!CreatePipe(&in, &out, nullptr, 0)) throw std::runtime_error("CreatePipe");
    constexpr BYTE payload[]{0,0,0,1,0x65,0xff};
    constexpr BYTE expected[]{'P','V','N','1',6,0,0,0,0x34,0x12,0,0,0,0,0,0,1,0,0,0,0,0,0,1,0x65,0xff};
    BYTE buffer[sizeof(expected)]{};
    DWORD count = 0;
    const bool sent = PipeWriter{out}(payload, sizeof(payload), 0x1234, true);
    CloseHandle(out);
    while (count < sizeof(buffer)) {
        DWORD got = 0;
        if (!ReadFile(in, buffer + count, DWORD(sizeof(buffer) - count), &got, nullptr) || !got)
            break;
        count += got;
    }
    CloseHandle(in);
    if (!sent || count != sizeof(expected) || std::memcmp(expected, buffer, sizeof(expected)))
        throw std::runtime_error("Bad encoder frame layout");
}
} // namespace

int wmain(int argc, wchar_t** argv) {
    try {
        if (argc == 2 && std::wstring_view(argv[1]) == L"--self-test") {
            testOptions();
            testControl();
            testQuality();
            testShader();
            std::puts("NVENC controls, Annex B envelope and WARP BGRA/scRGB to BT.709 conversion verified");
            return 0;
        }
        return capture(parse(argc, argv));
    } catch (const std::exception& ex) {
        std::fprintf(stderr, "Native encoding unavailable: %s\n", ex.what());
        return 1;
    }
}
