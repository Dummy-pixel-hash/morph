// SPDX-License-Identifier: GPL-2.0-or-later
// One oversized triangle; native HWND swap chain ignores the alpha channel.
struct V { float4 p : SV_Position; float2 uv : TEXCOORD0; };
V vs_main(uint id : SV_VertexID) {
    V v; v.uv = float2((id << 1) & 2, id & 2);
    v.p = float4(v.uv.x * 2 - 1, 1 - v.uv.y * 2, 0, 1); return v;
}
Texture2D source : register(t0);
SamplerState linear_clamp : register(s0);
float4 ps_main(V v) : SV_Target { return float4(source.Sample(linear_clamp, v.uv).rgb, 1); }
