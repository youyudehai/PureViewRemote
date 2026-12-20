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
        if (!api_.nvEncGetEncodePresetConfigEx || !api_.nvEncReconfigureEncoder)
            throw std::runtime_error("Missing NVENC low-latency support");
        NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS open{};
        open.version = NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS_VER;
        open.apiVersion = NVENCAPI_VERSION;
        open.device = device;
        open.deviceType = NV_ENC_DEVICE_TYPE_DIRECTX;
        nvCheck(api_.nvEncOpenEncodeSessionEx(&open, &session_), "Open NVENC session");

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

        NV_ENC_CAPS_PARAM cap{};
        cap.version = NV_ENC_CAPS_PARAM_VER;
        cap.capsToQuery = NV_ENC_CAPS_SUPPORT_DYN_BITRATE_CHANGE;
        int dynamic = 0;
        nvCheck(api_.nvEncGetEncodeCaps(session_, init_.encodeGUID, &cap, &dynamic), "Query dynamic bitrate");
        if (!dynamic) throw std::runtime_error("Driver does not support dynamic bitrate");
        NV_ENC_PRESET_CONFIG preset{};
        preset.version = NV_ENC_PRESET_CONFIG_VER;
        preset.presetCfg.version = NV_ENC_CONFIG_VER;
        nvCheck(api_.nvEncGetEncodePresetConfigEx(session_, init_.encodeGUID, init_.presetGUID,
                init_.tuningInfo, &preset), "Configure low-latency preset");
        cfg_ = preset.presetCfg;
        configure(cfg_, opts);
        init_.encodeConfig = &cfg_;
        nvCheck(api_.nvEncInitializeEncoder(session_, &init_), "Initialize NVENC");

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

    void rate(UINT mbps) {
        if (cfg_.rcParams.averageBitRate == mbps * 1000000u) return;
        // Keep the GOP, reference state, dimensions and timing unchanged.
        // No reset or forced refresh when the rate controller adjusts bitrate.
        auto next = cfg_;
        setBitrate(next, mbps, init_.frameRateNum);
        NV_ENC_RECONFIGURE_PARAMS change{};
        change.version = NV_ENC_RECONFIGURE_PARAMS_VER;
        change.reInitEncodeParams = init_;
        change.reInitEncodeParams.encodeConfig = &next;
        nvCheck(api_.nvEncReconfigureEncoder(session_, &change), "Reconfigure bitrate");
        cfg_ = next;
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
