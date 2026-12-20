#pragma once

// Both GPU backends use the same linear scRGB to SDR transform. The caller
// supplies 80 / whiteNits and samples the desktop before applying the curve.
inline constexpr char kHdrToneMap[] = R"HLSL(
float2 desktopUV(float2 uv, uint rotation) {
    if (rotation == 2) uv = float2(uv.y, 1.0 - uv.x);
    if (rotation == 3) uv = 1.0 - uv;
    if (rotation == 4) uv = float2(1.0 - uv.y, uv.x);
    return uv;
}

float3 toneMapScRGB(float3 source, float whiteScale) {
    float3 rgb = source * whiteScale;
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
    // BT.709 OETF.
    rgb = max(rgb, 0.0);
    rgb = lerp(4.5 * rgb, 1.099 * pow(rgb, 0.45) - 0.099, step(0.018, rgb));
    return rgb;
}
)HLSL";
