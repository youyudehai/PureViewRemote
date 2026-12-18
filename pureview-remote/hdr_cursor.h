#pragma once

#include <windows.h>
#include <d3d11.h>
#include <wrl/client.h>
#include <algorithm>

// The caller is DPI-aware and checks DXGI's hardware pointer visibility.
class HdrCursor {
public:
    explicit HdrCursor(ID3D11Device* device) : device_(device) {}

    // Borrowed view. Negative origins are valid for partially clipped cursors.
    ID3D11ShaderResourceView* update(RECT desktopRect, int& left, int& top) {
        left = top = 0;
        CURSORINFO ci{};
        ci.cbSize = sizeof(ci);
        if (!device_ || !GetCursorInfo(&ci) || !(ci.flags & CURSOR_SHOWING) || !ci.hCursor)
            return nullptr;
        if (ci.hCursor != cursor_ && !load(ci.hCursor))
            return nullptr;
        left = ci.ptScreenPos.x - desktopRect.left - hotX_;
        top = ci.ptScreenPos.y - desktopRect.top - hotY_;
        if (left + width_ <= 0 || top + height_ <= 0 ||
            left >= desktopRect.right - desktopRect.left || top >= desktopRect.bottom - desktopRect.top)
            return nullptr;
        return view_.Get();
    }

private:
    Microsoft::WRL::ComPtr<ID3D11Device> device_;
    Microsoft::WRL::ComPtr<ID3D11ShaderResourceView> view_;
    HCURSOR cursor_ = nullptr; // borrowed from GetCursorInfo
    int hotX_ = 0, hotY_ = 0, width_ = 0, height_ = 0;

    bool load(HCURSOR cursor) {
        ICONINFO icon{};
        if (!GetIconInfo(cursor, &icon))
            return false;
        BITMAP bm{};
        const bool color = icon.hbmColor != nullptr;
        const int got = GetObjectW(color ? icon.hbmColor : icon.hbmMask, sizeof(bm), &bm);
        if (icon.hbmColor) DeleteObject(icon.hbmColor);
        if (icon.hbmMask) DeleteObject(icon.hbmMask);
        const int w = bm.bmWidth, h = color ? bm.bmHeight : bm.bmHeight / 2;
        if (!got || w <= 0 || h <= 0 || w > 1024 || h > 1024)
            return false;

        HDC dc = CreateCompatibleDC(nullptr);
        if (!dc) return false;
        BITMAPINFO info{};
        info.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        info.bmiHeader.biWidth = w;
        info.bmiHeader.biHeight = -2 * h; // top-down, one image per background
        info.bmiHeader.biPlanes = 1;
        info.bmiHeader.biBitCount = 32;
        info.bmiHeader.biCompression = BI_RGB;
        void* bits = nullptr;
        HBITMAP dib = CreateDIBSection(dc, &info, DIB_RGB_COLORS, &bits, nullptr, 0);
        HGDIOBJ previous = dib && bits ? SelectObject(dc, dib) : nullptr;
        bool ok = false;
        if (previous && previous != HGDI_ERROR) {
            auto* pixels = static_cast<DWORD*>(bits);
            const int count = w * h;
            std::fill_n(pixels, count, 0xff000000u);
            std::fill_n(pixels + count, count, 0xffffffffu);
            ok = DrawIconEx(dc, 0, 0, cursor, w, h, 0, nullptr, DI_NORMAL | DI_NOMIRROR) &&
                 DrawIconEx(dc, 0, h, cursor, w, h, 0, nullptr, DI_NORMAL | DI_NOMIRROR) &&
                 GdiFlush();
            SelectObject(dc, previous);
            if (ok) {
                // RGB over black is already premultiplied. The difference over
                // white recovers transparency even when GDI ignores the alpha byte.
                for (int i = 0; i < count; ++i) {
                    const DWORD black = pixels[i], white = pixels[count + i];
                    int delta = 255;
                    for (int shift = 0; shift < 24; shift += 8)
                        delta = (std::min)(delta, int((white >> shift) & 255) - int((black >> shift) & 255));
                    // A static texture cannot invert the desktop for monochrome XOR pixels.
                    pixels[i] = delta < 0 ? 0xff808080u :
                        (black & 0x00ffffffu) | (DWORD(255 - delta) << 24);
                }
                ok = upload(pixels, w, h);
            }
        }
        DeleteDC(dc);
        if (dib) DeleteObject(dib);
        if (!ok) return false;
        cursor_ = cursor;
        width_ = w;
        height_ = h;
        hotX_ = static_cast<int>(icon.xHotspot);
        hotY_ = static_cast<int>(icon.yHotspot);
        return true;
    }

    bool upload(const DWORD* pixels, int w, int h) {
        D3D11_TEXTURE2D_DESC desc{};
        desc.Width = w;
        desc.Height = h;
        desc.MipLevels = desc.ArraySize = desc.SampleDesc.Count = 1;
        desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        desc.Usage = D3D11_USAGE_IMMUTABLE;
        desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        const D3D11_SUBRESOURCE_DATA data{pixels, static_cast<UINT>(w * sizeof(DWORD)), 0};
        Microsoft::WRL::ComPtr<ID3D11Texture2D> texture;
        Microsoft::WRL::ComPtr<ID3D11ShaderResourceView> view;
        if (FAILED(device_->CreateTexture2D(&desc, &data, texture.GetAddressOf())) ||
            FAILED(device_->CreateShaderResourceView(texture.Get(), nullptr, view.GetAddressOf())))
            return false;
        view_.Swap(view);
        return true;
    }
};
