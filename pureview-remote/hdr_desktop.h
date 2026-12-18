#pragma once

#include <windows.h>
#include <d3d11.h>
#include <dxgi1_5.h>
#include <wrl/client.h>

#include <chrono>
#include <cstdio>
#include <stdexcept>

// Single-output, single-threaded duplication. The caller sets per-monitor DPI
// awareness before construction and uses the same immediate context to render.
class HdrDesktop final {
    template<typename T> using ComPtr = Microsoft::WRL::ComPtr<T>;
    static constexpr DXGI_FORMAT kFormat = DXGI_FORMAT_R16G16B16A16_FLOAT;

    ComPtr<IDXGIFactory1> factory_;
    ComPtr<ID3D11Device> device_;
    ComPtr<ID3D11DeviceContext> context_;
    ComPtr<IDXGIOutputDuplication> duplication_;
    ComPtr<ID3D11Texture2D> texture_;
    ComPtr<ID3D11ShaderResourceView> view_;
    RECT desktopRect_{};
    DXGI_MODE_ROTATION rotation_ = DXGI_MODE_ROTATION_IDENTITY;
    UINT width_ = 0;
    UINT height_ = 0;
    bool drawMouse_;
    bool pointerVisible_ = false;

    static void check(HRESULT hr, const char* operation) {
        if (FAILED(hr)) {
            char message[160]{};
            std::snprintf(message, sizeof message, "%s failed (HRESULT 0x%08lX)",
                          operation, static_cast<unsigned long>(hr));
            throw std::runtime_error(message);
        }
    }

    // After AcquireNextFrame succeeds even a failed texture query must release
    // ownership. On the normal path also report errors from ReleaseFrame.
    struct FrameLease {
        IDXGIOutputDuplication* owner;
        ~FrameLease() { if (owner) owner->ReleaseFrame(); }
        void release() {
            const HRESULT hr = owner->ReleaseFrame();
            owner = nullptr;
            check(hr, "ReleaseFrame");
        }
    };

    void open(IDXGIAdapter1* adapter, const ComPtr<IDXGIOutput>& output, RECT desktopRect) {
        ComPtr<IDXGIOutput5> output5;
        check(output.As(&output5), "Query IDXGIOutput5");
        // A forced capture may run even when Windows misreports HDR status.
        // Validate the delivered texture in acquire() instead of the monitor.
        desktopRect_ = desktopRect;
        const LONG w = desktopRect_.right - desktopRect_.left;
        const LONG h = desktopRect_.bottom - desktopRect_.top;
        if (w <= 0 || h <= 0)
            throw std::runtime_error("Invalid HDR display geometry");

        const D3D_FEATURE_LEVEL level = D3D_FEATURE_LEVEL_11_0;
        check(D3D11CreateDevice(adapter, D3D_DRIVER_TYPE_UNKNOWN, nullptr, 0,
                                &level, 1, D3D11_SDK_VERSION, device_.GetAddressOf(),
                                nullptr, context_.GetAddressOf()), "D3D11CreateDevice");
        // Include the required DXGI compatibility format in the negotiation.
        // acquire() rejects an actual BGRA frame rather than misreading it as HDR.
        const DXGI_FORMAT formats[] = {kFormat, DXGI_FORMAT_B8G8R8A8_UNORM};
        check(output5->DuplicateOutput1(device_.Get(), 0, 2, formats,
                                        duplication_.GetAddressOf()), "DuplicateOutput1 (FP16)");
        DXGI_OUTDUPL_DESC desc{};
        duplication_->GetDesc(&desc);
        rotation_ = desc.Rotation;
        if (rotation_ == DXGI_MODE_ROTATION_UNSPECIFIED)
            rotation_ = DXGI_MODE_ROTATION_IDENTITY;
        // DXGI always delivers an unrotated surface. The shader transforms UVs
        // back into the upright desktop coordinate system, including portrait.
        const bool portrait = rotation_ == DXGI_MODE_ROTATION_ROTATE90 ||
                              rotation_ == DXGI_MODE_ROTATION_ROTATE270;
        width_ = static_cast<UINT>(portrait ? h : w);
        height_ = static_cast<UINT>(portrait ? w : h);

        D3D11_TEXTURE2D_DESC tex{};
        tex.Width = width_;
        tex.Height = height_;
        tex.MipLevels = 1;
        tex.ArraySize = 1;
        tex.Format = kFormat;
        tex.SampleDesc.Count = 1;
        tex.Usage = D3D11_USAGE_DEFAULT;
        tex.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        check(device_->CreateTexture2D(&tex, nullptr, texture_.GetAddressOf()),
              "CreateTexture2D (FP16 desktop)");
        check(device_->CreateShaderResourceView(texture_.Get(), nullptr, view_.GetAddressOf()),
              "CreateShaderResourceView (FP16 desktop)");
    }

public:
    explicit HdrDesktop(const wchar_t* deviceName, bool drawMouse) : drawMouse_(drawMouse) {
        if (!deviceName || !*deviceName)
            throw std::runtime_error("Missing HDR display device name");
        check(CreateDXGIFactory1(IID_PPV_ARGS(factory_.GetAddressOf())), "CreateDXGIFactory1");
        for (UINT a = 0; ; ++a) {
            ComPtr<IDXGIAdapter1> adapter;
            HRESULT hr = factory_->EnumAdapters1(a, adapter.GetAddressOf());
            if (hr == DXGI_ERROR_NOT_FOUND) break;
            check(hr, "EnumAdapters1");
            for (UINT i = 0; ; ++i) {
                ComPtr<IDXGIOutput> output;
                hr = adapter->EnumOutputs(i, output.GetAddressOf());
                if (hr == DXGI_ERROR_NOT_FOUND) break;
                check(hr, "EnumOutputs");
                DXGI_OUTPUT_DESC desc{};
                check(output->GetDesc(&desc), "GetDesc");
                if (desc.AttachedToDesktop &&
                    CompareStringOrdinal(desc.DeviceName, -1, deviceName, -1, TRUE) == CSTR_EQUAL) {
                    open(adapter.Get(), output, desc.DesktopCoordinates);
                    return;
                }
            }
        }
        throw std::runtime_error("Selected HDR display is not attached to the desktop");
    }
    HdrDesktop(const HdrDesktop&) = delete;
    HdrDesktop& operator=(const HdrDesktop&) = delete;

    ID3D11Device* device() const noexcept { return device_.Get(); }
    ID3D11DeviceContext* context() const noexcept { return context_.Get(); }
    DXGI_MODE_ROTATION rotation() const noexcept { return rotation_; }
    RECT desktopRect() const noexcept { return desktopRect_; }
    bool pointerVisible() const noexcept { return pointerVisible_; }

    static bool hasDesktopImage(const DXGI_OUTDUPL_FRAME_INFO& info) noexcept {
        return info.LastPresentTime.QuadPart != 0 && info.AccumulatedFrames != 0;
    }

    // Borrowed SRV remains valid until destruction. With a zero timeout the
    // caller can immediately reuse the last image after a cursor-only update.
    ID3D11ShaderResourceView* acquire(UINT timeoutMs) {
        using Clock = std::chrono::steady_clock;
        const auto deadline = Clock::now() + std::chrono::milliseconds(timeoutMs);
        for (;;) {
            if (!factory_->IsCurrent())
                throw std::runtime_error("Display topology changed during HDR capture");
            DXGI_OUTDUPL_FRAME_INFO info{};
            ComPtr<IDXGIResource> resource;
            const HRESULT hr = duplication_->AcquireNextFrame(timeoutMs, &info, resource.GetAddressOf());
            if (hr == DXGI_ERROR_WAIT_TIMEOUT) return nullptr;
            check(hr, "AcquireNextFrame");
            FrameLease frame{duplication_.Get()};
            if (drawMouse_ && info.LastMouseUpdateTime.QuadPart != 0)
                pointerVisible_ = info.PointerPosition.Visible != FALSE;

            // A pointer-only notification can carry a stale or even BGRA
            // resource on an FP16 desktop. Never query or copy that texture.
            if (hasDesktopImage(info)) {
                copyDesktop(resource);
                frame.release();
                return view_.Get();
            }
            frame.release();
            if (!timeoutMs) return nullptr;
            // Pointer movement must not restart the first-frame timeout.
            const auto remaining = std::chrono::ceil<std::chrono::milliseconds>(deadline - Clock::now());
            if (remaining.count() <= 0) return nullptr;
            timeoutMs = static_cast<UINT>(remaining.count());
        }
    }

private:
    void copyDesktop(const ComPtr<IDXGIResource>& resource) {
        if (!resource) throw std::runtime_error("Missing DXGI desktop resource");
        ComPtr<ID3D11Texture2D> source;
        check(resource.As(&source), "Query desktop texture");
        D3D11_TEXTURE2D_DESC desc{};
        source->GetDesc(&desc);
        // Verify the actual resource on every frame. A driver may provide an
        // 8-bit surface even when FP16 was requested via DuplicateOutput1.
        if (desc.Format != kFormat) {
            std::fprintf(stderr, "Expected FP16 desktop, received DXGI format %u\n",
                         static_cast<unsigned>(desc.Format));
            throw std::runtime_error("HDR duplication did not supply an FP16 scRGB texture");
        }
        if (desc.Width != width_ || desc.Height != height_ ||
            desc.MipLevels != 1 || desc.ArraySize != 1 ||
            desc.SampleDesc.Count != 1 || desc.SampleDesc.Quality != 0)
            throw std::runtime_error("HDR desktop texture geometry changed");

        context_->CopyResource(texture_.Get(), source.Get());
    }
};
