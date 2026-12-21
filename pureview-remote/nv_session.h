#pragma once
// NVIDIA's installed display driver provides the implementation. No vendor
// binary is bundled. The API declaration is pinned by build_nvenc.py.
#include "nv_capture.h"
#include "nvcodec/nvEncodeAPI.h"

namespace pv {
struct Options {
    std::wstring device;
    UINT width, height, fps, mbps, gop;
    bool hevc;
    GUID preset;
    UINT hdrWhiteMilliNits = 0; // 0 selects unmodified BGRA desktop capture.
    bool office = false;
};

inline void setBitrate(NV_ENC_CONFIG& cfg, UINT mbps, UINT fps) {
    auto& rc = cfg.rcParams;
    rc.averageBitRate = rc.maxBitRate = mbps * 1000000u;
    // Two frames of leeway for a keyframe without a large VBV backlog.
    rc.vbvBufferSize = 2 * rc.averageBitRate / fps;
    rc.vbvInitialDelay = rc.vbvBufferSize;
}

inline void configure(NV_ENC_CONFIG& cfg, const Options& opts) {
    cfg.version = NV_ENC_CONFIG_VER;
    cfg.gopLength = opts.gop;
    cfg.frameIntervalP = 1; // No B frames.
    cfg.frameFieldMode = NV_ENC_PARAMS_FRAME_FIELD_MODE_FRAME;
    cfg.profileGUID = opts.hevc ? NV_ENC_HEVC_PROFILE_MAIN_GUID : NV_ENC_H264_PROFILE_HIGH_GUID;
    auto& rc = cfg.rcParams;
    rc.version = NV_ENC_RC_PARAMS_VER;
    rc.rateControlMode = NV_ENC_PARAMS_RC_CBR;
    rc.multiPass = NV_ENC_MULTI_PASS_DISABLED;
    rc.enableLookahead = rc.enableExtLookahead = rc.lookaheadDepth = 0;
    rc.zeroReorderDelay = 1;
    if (opts.office) {
        // Avoid shifting bits from high-frequency glyphs into flat page
        // backgrounds. Override driver preset defaults even on fallback.
        rc.enableAQ = rc.aqStrength = rc.enableTemporalAQ = 0;
    }
    setBitrate(cfg, opts.mbps, opts.fps);

    NV_ENC_CONFIG_H264_VUI_PARAMETERS vui{};
    vui.videoSignalTypePresentFlag = vui.colourDescriptionPresentFlag = 1;
    vui.videoFormat = NV_ENC_VUI_VIDEO_FORMAT_UNSPECIFIED;
    vui.colourPrimaries = NV_ENC_VUI_COLOR_PRIMARIES_BT709;
    vui.transferCharacteristics = NV_ENC_VUI_TRANSFER_CHARACTERISTIC_BT709;
    vui.colourMatrix = NV_ENC_VUI_MATRIX_COEFFS_BT709;
    if (opts.hevc) {
        auto& hevc = cfg.encodeCodecConfig.hevcConfig;
        hevc.idrPeriod = opts.gop;
        hevc.chromaFormatIDC = 1;
        hevc.pixelBitDepthMinus8 = 0;
        hevc.disableSPSPPS = 0;
        hevc.repeatSPSPPS = 1;
        hevc.useBFramesAsRef = NV_ENC_BFRAME_REF_MODE_DISABLED;
        hevc.hevcVUIParameters = vui;
    } else {
        auto& avc = cfg.encodeCodecConfig.h264Config;
        avc.idrPeriod = opts.gop;
        avc.chromaFormatIDC = 1;
        avc.disableSPSPPS = 0;
        avc.repeatSPSPPS = 1;
        avc.useBFramesAsRef = NV_ENC_BFRAME_REF_MODE_DISABLED;
        avc.h264VUIParameters = vui;
    }
}

inline void nvCheck(NVENCSTATUS code, const char* operation) {
    if (code != NV_ENC_SUCCESS) {
        std::fprintf(stderr, "NVENC status %d\n", static_cast<int>(code));
        throw std::runtime_error(operation);
    }
}

// SDK 12.1 has a capability bit for temporal AQ, not spatial AQ or multipass.
// Check CBR support and let the driver validate the exact optional combination.
inline void initializeEncoder(const NV_ENCODE_API_FUNCTION_LIST& api, void* device,
                              const Options& opts, void*& session,
                              NV_ENC_INITIALIZE_PARAMS& init, NV_ENC_CONFIG& cfg) {
    const auto original = init;
    bool enhance = IsEqualGUID(opts.preset, NV_ENC_PRESET_P5_GUID);
    for (;;) {
        NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS open{};
        open.version = NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS_VER;
        open.apiVersion = NVENCAPI_VERSION;
        open.device = device;
        open.deviceType = NV_ENC_DEVICE_TYPE_DIRECTX;
        nvCheck(api.nvEncOpenEncodeSessionEx(&open, &session), "Open NVENC session");

        init = original;
        NV_ENC_CAPS_PARAM cap{};
        cap.version = NV_ENC_CAPS_PARAM_VER;
        cap.capsToQuery = NV_ENC_CAPS_SUPPORT_DYN_BITRATE_CHANGE;
        int dynamic = 0;
        nvCheck(api.nvEncGetEncodeCaps(session, init.encodeGUID, &cap, &dynamic), "Query dynamic bitrate");
        if (!dynamic) throw std::runtime_error("Driver does not support dynamic bitrate");
        NV_ENC_PRESET_CONFIG preset{};
        preset.version = NV_ENC_PRESET_CONFIG_VER;
        preset.presetCfg.version = NV_ENC_CONFIG_VER;
        nvCheck(api.nvEncGetEncodePresetConfigEx(session, init.encodeGUID, init.presetGUID,
                init.tuningInfo, &preset), "Configure low-latency preset");
        cfg = preset.presetCfg;
        configure(cfg, opts);
        if (enhance) {
            cap.capsToQuery = NV_ENC_CAPS_SUPPORTED_RATECONTROL_MODES;
            int modes = 0;
            enhance = api.nvEncGetEncodeCaps(session, init.encodeGUID, &cap, &modes) == NV_ENC_SUCCESS
                      && (modes & NV_ENC_PARAMS_RC_CBR) != 0;
            if (enhance) {
                // Both passes work on the current frame. Other P5 streams
                // keep the existing mild spatial AQ.
                auto& rc = cfg.rcParams;
                if (!opts.office) {
                    rc.enableAQ = 1;
                    rc.aqStrength = 4;
                }
                rc.enableTemporalAQ = 0;
                rc.multiPass = NV_ENC_TWO_PASS_QUARTER_RESOLUTION;
            }
        }
        init.encodeConfig = &cfg;
        const auto status = api.nvEncInitializeEncoder(session, &init);
        if (status == NV_ENC_SUCCESS || !enhance) {
            nvCheck(status, "Initialize NVENC");
            return;
        }

        // Never reuse a failed session or its possibly modified preset.
        // Retry exactly once with the original P5 low-latency configuration.
        auto failed = session;
        session = nullptr;
        nvCheck(api.nvEncDestroyEncoder(failed), "Close rejected NVENC session");
        enhance = false;
    }
}

inline bool reconfigureRate(const NV_ENCODE_API_FUNCTION_LIST& api, void* session,
                            const NV_ENC_INITIALIZE_PARAMS& init, NV_ENC_CONFIG& cfg, UINT mbps) {
    if (cfg.rcParams.averageBitRate == mbps * 1000000u) return true;
    // Keep GOP, rate-control features and references unchanged. A rejected
    // rate must not tear down a working stream or mutate the active settings.
    auto next = cfg;
    setBitrate(next, mbps, init.frameRateNum);
    NV_ENC_RECONFIGURE_PARAMS change{};
    change.version = NV_ENC_RECONFIGURE_PARAMS_VER;
    change.reInitEncodeParams = init;
    change.reInitEncodeParams.encodeConfig = &next;
    const auto status = api.nvEncReconfigureEncoder(session, &change);
    if (status == NV_ENC_ERR_UNSUPPORTED_PARAM || status == NV_ENC_ERR_INVALID_PARAM ||
        status == NV_ENC_ERR_UNIMPLEMENTED) return false;
    nvCheck(status, "Reconfigure bitrate");
    cfg = next;
    return true;
}

// One outstanding picture, synchronous operation on the same thread as
// D3D11. NVENC only owns its input between MapInput and UnmapInput.
class NvSession {
    HMODULE driver_ = nullptr;
    NV_ENCODE_API_FUNCTION_LIST api_{};
    NV_ENC_INITIALIZE_PARAMS init_{};
    NV_ENC_CONFIG cfg_{};
    void* session_ = nullptr;
    NV_ENC_REGISTERED_PTR input_ = nullptr;
    NV_ENC_OUTPUT_PTR output_ = nullptr;
    uint32_t index_ = 0;

public:
    NvSession() = default;
    NvSession(const NvSession&) = delete;
    NvSession& operator=(const NvSession&) = delete;

    ~NvSession() {
        if (output_) api_.nvEncDestroyBitstreamBuffer(session_, output_);
        if (input_) api_.nvEncUnregisterResource(session_, input_);
        if (session_) api_.nvEncDestroyEncoder(session_);
        if (driver_) FreeLibrary(driver_);
    }

    void open(const Options& opts, ID3D11Device* device, ID3D11Texture2D* nv12) {
        driver_ = LoadLibraryExW(L"nvEncodeAPI64.dll", nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
        if (!driver_) throw std::runtime_error("NVIDIA encoder driver unavailable");
        auto create = reinterpret_cast<decltype(&NvEncodeAPICreateInstance)>(
            GetProcAddress(driver_, "NvEncodeAPICreateInstance"));
        if (!create) throw std::runtime_error("Missing NVIDIA codec API");
        api_.version = NV_ENCODE_API_FUNCTION_LIST_VER;
        nvCheck(create(&api_), "Load NVENC 12.1");
        if (!api_.nvEncGetEncodeCaps || !api_.nvEncGetEncodePresetConfigEx ||
            !api_.nvEncInitializeEncoder || !api_.nvEncReconfigureEncoder || !api_.nvEncDestroyEncoder)
            throw std::runtime_error("Missing NVENC low-latency support");
        init_.version = NV_ENC_INITIALIZE_PARAMS_VER;
        init_.encodeGUID = opts.hevc ? NV_ENC_CODEC_HEVC_GUID : NV_ENC_CODEC_H264_GUID;
        init_.presetGUID = opts.preset;
        init_.tuningInfo = IsEqualGUID(opts.preset, NV_ENC_PRESET_P5_GUID)
            ? NV_ENC_TUNING_INFO_LOW_LATENCY : NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY;
        init_.encodeWidth = init_.maxEncodeWidth = init_.darWidth = opts.width;
        init_.encodeHeight = init_.maxEncodeHeight = init_.darHeight = opts.height;
        init_.frameRateNum = opts.fps;
        init_.frameRateDen = 1;
        init_.enablePTD = 1;

        initializeEncoder(api_, device, opts, session_, init_, cfg_);

        NV_ENC_REGISTER_RESOURCE registration{};
        registration.version = NV_ENC_REGISTER_RESOURCE_VER;
        registration.resourceType = NV_ENC_INPUT_RESOURCE_TYPE_DIRECTX;
        registration.width = opts.width;
        registration.height = opts.height;
        registration.resourceToRegister = nv12;
        registration.bufferFormat = NV_ENC_BUFFER_FORMAT_NV12;
        registration.bufferUsage = NV_ENC_INPUT_IMAGE;
        nvCheck(api_.nvEncRegisterResource(session_, &registration), "Register NV12 texture");
        input_ = registration.registeredResource;
        NV_ENC_CREATE_BITSTREAM_BUFFER output{};
        output.version = NV_ENC_CREATE_BITSTREAM_BUFFER_VER;
        nvCheck(api_.nvEncCreateBitstreamBuffer(session_, &output), "Allocate bitstream");
        output_ = output.bitstreamBuffer;
    }

    bool rate(UINT mbps) {
        return reconfigureRate(api_, session_, init_, cfg_, mbps);
    }

    template<class Sink>
    bool encode(uint64_t timestamp, bool requestIdr, Sink write) {
        NV_ENC_MAP_INPUT_RESOURCE map{};
        map.version = NV_ENC_MAP_INPUT_RESOURCE_VER;
        map.registeredResource = input_;
        nvCheck(api_.nvEncMapInputResource(session_, &map), "Map NV12 input");
        NV_ENC_PIC_PARAMS frame{};
        frame.version = NV_ENC_PIC_PARAMS_VER;
        frame.pictureStruct = NV_ENC_PIC_STRUCT_FRAME;
        frame.inputBuffer = map.mappedResource;
        frame.bufferFmt = map.mappedBufferFmt;
        frame.inputWidth = init_.encodeWidth;
        frame.inputHeight = init_.encodeHeight;
        frame.inputTimeStamp = timestamp;
        frame.inputDuration = 1000000 / init_.frameRateNum;
        frame.outputBitstream = output_;
        frame.frameIdx = index_++;
        if (requestIdr || frame.frameIdx == 0)
            frame.encodePicFlags = NV_ENC_PIC_FLAG_FORCEIDR | NV_ENC_PIC_FLAG_OUTPUT_SPSPPS;
        auto encoded = api_.nvEncEncodePicture(session_, &frame);
        NV_ENC_LOCK_BITSTREAM bits{};
        bits.version = NV_ENC_LOCK_BITSTREAM_VER;
        bits.outputBitstream = output_;
        // NEED_MORE_INPUT indicates unexpected buffering. Let the host use
        // its fallback instead of queuing more frames behind this one.
        if (encoded != NV_ENC_SUCCESS) {
            api_.nvEncUnmapInputResource(session_, map.mappedResource);
            nvCheck(encoded, "Submit picture");
        }
        auto locked = api_.nvEncLockBitstream(session_, &bits);
        bool sent = false;
        if (locked == NV_ENC_SUCCESS) {
            // Exactly one synchronous picture is outstanding. The receiver
            // also checks the actual parameter sets and IDR NAL before use.
            sent = write(bits.bitstreamBufferPtr, bits.bitstreamSizeInBytes,
                         timestamp, bits.pictureType == NV_ENC_PIC_TYPE_IDR ||
                         (frame.encodePicFlags & NV_ENC_PIC_FLAG_FORCEIDR) != 0);
        }
        auto unlocked = locked == NV_ENC_SUCCESS ? api_.nvEncUnlockBitstream(session_, output_) : locked;
        auto unmapped = api_.nvEncUnmapInputResource(session_, map.mappedResource);
        nvCheck(locked, "Read encoded picture");
        nvCheck(unlocked, "Unlock bitstream");
        nvCheck(unmapped, "Unmap NV12 input");
        return sent;
    }
};
} // namespace pv
