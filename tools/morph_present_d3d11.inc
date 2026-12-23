/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Included only in an explicitly shader-enabled Windows build, after generated
 * morph_vs/morph_ps DXBC arrays. One dedicated render worker owns every COM object below. */
#ifdef MORPH_WITH_D3D11
#include <d3d11.h>
#include <dxgi1_3.h>
#include <dwmapi.h>
#define MC(o,m,...) ((o)->lpVtbl->m((o), ##__VA_ARGS__))
#define MREL(o) do { if (o) { MC(o,Release); (o)=NULL; } } while(0)
typedef struct MorphD3D {
    ID3D11Device *dev;
    ID3D11DeviceContext *ctx;
    IDXGISwapChain2 *swap;
    ID3D11RenderTargetView *rt;
    ID3D11Texture2D *texture;
    ID3D11ShaderResourceView *srv;
    ID3D11VertexShader *vs;
    ID3D11PixelShader *ps;
    ID3D11SamplerState *sampler;
    HANDLE latency;
    UINT client_w, client_h;
    uint64_t generation, sequence;
    bool synced;
} MorphD3D;
static void morph_d3d_close(MorphD3D *p)
{
    if (p->ctx) { MC(p->ctx,ClearState); MC(p->ctx,Flush); }
    MREL(p->srv); MREL(p->texture); MREL(p->rt);
    MREL(p->sampler); MREL(p->vs); MREL(p->ps);
    if (p->latency) { CloseHandle(p->latency); }
    MREL(p->swap); MREL(p->ctx); MREL(p->dev);
    memset(p,0,sizeof(*p));
}
static HRESULT morph_d3d_open(MorphD3D *p, HWND hwnd)
{
    IDXGIDevice *gd = NULL;
    IDXGIAdapter *adapter = NULL;
    IDXGIAdapter1 *adapter1 = NULL;
    IDXGIFactory2 *factory = NULL;
    IDXGISwapChain1 *sc = NULL;
    DXGI_ADAPTER_DESC1 ad = {0};
    D3D_FEATURE_LEVEL selected;
    const D3D_FEATURE_LEVEL levels[] = {D3D_FEATURE_LEVEL_11_0,D3D_FEATURE_LEVEL_10_1,
                                        D3D_FEATURE_LEVEL_10_0};
    DXGI_SWAP_CHAIN_DESC1 sd = {0};
    D3D11_SAMPLER_DESC sampler = {0};
    HRESULT hr = D3D11CreateDevice(NULL,D3D_DRIVER_TYPE_HARDWARE,NULL,
        D3D11_CREATE_DEVICE_BGRA_SUPPORT, levels, ARRAYSIZE(levels),D3D11_SDK_VERSION,
        &p->dev,&selected,&p->ctx);
#define MORPH_CHECK(expr) do {hr=(expr); if (FAILED(hr)) {goto done;} } while(0)
    if (FAILED(hr)) { goto done; }
    if (selected < D3D_FEATURE_LEVEL_10_0) { hr=DXGI_ERROR_UNSUPPORTED; goto done; }
    MORPH_CHECK(MC(p->dev,QueryInterface,&IID_IDXGIDevice,(void **)&gd));
    MORPH_CHECK(MC(gd,GetAdapter,&adapter));
    MORPH_CHECK(MC(adapter,QueryInterface,&IID_IDXGIAdapter1,(void **)&adapter1));
    MORPH_CHECK(MC(adapter1,GetDesc1,&ad));
    if (ad.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) { hr=DXGI_ERROR_UNSUPPORTED; goto done; }
    MORPH_CHECK(MC(adapter,GetParent,&IID_IDXGIFactory2,(void **)&factory));
    sd.Width=1; sd.Height=1; sd.Format=DXGI_FORMAT_B8G8R8A8_UNORM;
    sd.SampleDesc.Count=1; sd.BufferUsage=DXGI_USAGE_RENDER_TARGET_OUTPUT;
    sd.BufferCount=2; sd.Scaling=DXGI_SCALING_STRETCH;
    sd.SwapEffect=DXGI_SWAP_EFFECT_FLIP_DISCARD; sd.AlphaMode=DXGI_ALPHA_MODE_IGNORE;
    sd.Flags=DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT;
    MORPH_CHECK(MC(factory,CreateSwapChainForHwnd,(IUnknown *)p->dev,hwnd,&sd,NULL,NULL,&sc));
    MORPH_CHECK(MC(factory,MakeWindowAssociation,hwnd,DXGI_MWA_NO_ALT_ENTER));
    MORPH_CHECK(MC(sc,QueryInterface,&IID_IDXGISwapChain2,(void **)&p->swap));
    MORPH_CHECK(MC(p->swap,SetMaximumFrameLatency,1));
    p->latency=MC(p->swap,GetFrameLatencyWaitableObject);
    if (!p->latency) { hr=E_FAIL; goto done; }
    MORPH_CHECK(MC(p->dev,CreateVertexShader,morph_vs,sizeof(morph_vs),NULL,&p->vs));
    MORPH_CHECK(MC(p->dev,CreatePixelShader,morph_ps,sizeof(morph_ps),NULL,&p->ps));
    sampler.Filter=D3D11_FILTER_MIN_MAG_LINEAR_MIP_POINT;
    sampler.AddressU=sampler.AddressV=sampler.AddressW=D3D11_TEXTURE_ADDRESS_CLAMP;
    sampler.MaxAnisotropy=1; sampler.ComparisonFunc=D3D11_COMPARISON_NEVER;
    sampler.MinLOD=0; sampler.MaxLOD=0;
    MORPH_CHECK(MC(p->dev,CreateSamplerState,&sampler,&p->sampler));
done:
    MREL(sc); MREL(factory); MREL(adapter1); MREL(adapter); MREL(gd);
    if (FAILED(hr)) { morph_d3d_close(p); }
    return hr;
#undef MORPH_CHECK
}
/* Release all old back-buffer references before ResizeBuffers. User-driven
 * extreme window geometry is bounded independently of guest dimensions. */
static HRESULT morph_d3d_target(MorphD3D *p, UINT w, UINT h)
{
    if (!w || !h || w > MORPH_FRAME_WIDTH || h > MORPH_FRAME_WIDTH ||
        (uint64_t)w*h > (uint64_t)MORPH_FRAME_WIDTH*MORPH_FRAME_HEIGHT) {
        return E_INVALIDARG;
    }
    if (p->rt && p->client_w==w && p->client_h==h) { return S_OK; }
    MC(p->ctx,OMSetRenderTargets,0,NULL,NULL); MREL(p->rt);
    HRESULT hr=MC(p->swap,ResizeBuffers,2,w,h,DXGI_FORMAT_UNKNOWN,
                  DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT);
    if (FAILED(hr)) { return hr; }
    ID3D11Texture2D *back=NULL;
    hr=MC(p->swap,GetBuffer,0,&IID_ID3D11Texture2D,(void **)&back);
    if (FAILED(hr)) { return hr; }
    hr=MC(p->dev,CreateRenderTargetView,(ID3D11Resource *)back,NULL,&p->rt);
    MREL(back);
    if (SUCCEEDED(hr)) { p->client_w=w; p->client_h=h; }
    return hr;
}
static HRESULT morph_d3d_sync(MorphD3D *p, const MorphSnapshot *s, MorphStats *stats)
{
    if (!s->width || !s->height) {
        ID3D11ShaderResourceView *none=NULL;
        MC(p->ctx,PSSetShaderResources,0,1,&none);
        MREL(p->srv); MREL(p->texture); p->synced=false;
        return S_OK;
    }
    if (!s->pixels || s->width<0 || s->width>MORPH_FRAME_WIDTH ||
        s->height<0 || s->height>MORPH_FRAME_HEIGHT ||
        (size_t)s->width*s->height*4 > s->capacity) { return E_INVALIDARG; }
    UINT pitch=(UINT)s->width*4;
    if (!p->texture || p->generation!=s->generation) {
        ID3D11ShaderResourceView *none=NULL;
        MC(p->ctx,PSSetShaderResources,0,1,&none); MREL(p->srv); MREL(p->texture);
        p->synced=false;
        D3D11_TEXTURE2D_DESC td={0};
        td.Width=s->width; td.Height=s->height; td.MipLevels=td.ArraySize=1;
        td.Format=DXGI_FORMAT_B8G8R8A8_UNORM; td.SampleDesc.Count=1;
        td.Usage=D3D11_USAGE_DEFAULT; td.BindFlags=D3D11_BIND_SHADER_RESOURCE;
        D3D11_SUBRESOURCE_DATA src={.pSysMem=s->pixels,.SysMemPitch=pitch};
        HRESULT hr=MC(p->dev,CreateTexture2D,&td,&src,&p->texture);
        if (FAILED(hr)) { return hr; }
        hr=MC(p->dev,CreateShaderResourceView,(ID3D11Resource *)p->texture,NULL,&p->srv);
        if (FAILED(hr)) { MREL(p->texture); return hr; }
        morph_add(stats,MS_UPLOAD,(uint64_t)pitch*s->height);
    } else if (!p->synced || p->sequence!=s->sequence) {
        unsigned spans=0; bool prev=false;
        for (int y=0;y<s->height;y++) {
            bool d=morph_dirty(&s->damage,y); spans+=d&&!prev; prev=d;
        }
        bool full=!p->synced || spans>16;
        for (int y=0;y<s->height;) {
            if (!full && !morph_dirty(&s->damage,y)) { y++; continue; }
            int first=y++;
            while(y<s->height && (full || morph_dirty(&s->damage,y))) { y++; }
            D3D11_BOX box={0,(UINT)first,0,(UINT)s->width,(UINT)y,1};
            MC(p->ctx,UpdateSubresource,(ID3D11Resource *)p->texture,0,&box,
               s->pixels+(size_t)first*pitch,pitch,0);
            morph_add(stats,MS_UPLOAD,(uint64_t)pitch*(y-first));
        }
    }
    p->generation=s->generation; p->sequence=s->sequence; p->synced=true;
    return S_OK;
}
static HRESULT morph_d3d_present(MorphD3D *p, const MorphSnapshot *s,
                                 UINT w, UINT h, MorphStats *stats)
{
    HRESULT hr=morph_d3d_target(p,w,h);
    if (FAILED(hr)) { return hr; }
    hr=morph_d3d_sync(p,s,stats);
    if (FAILED(hr)) { return hr; }
    morph_gauge(stats,MS_GPU_ESTIMATE,8ULL*w*h+4ULL*s->width*s->height);
    const FLOAT black[4]={0,0,0,1};
    MC(p->ctx,OMSetRenderTargets,1,&p->rt,NULL);
    MC(p->ctx,ClearRenderTargetView,p->rt,black);
    if (p->srv) {
        RECT r=morph_viewport(s->width,s->height,w,h);
        D3D11_VIEWPORT vp={(FLOAT)r.left,(FLOAT)r.top,(FLOAT)(r.right-r.left),
                           (FLOAT)(r.bottom-r.top),0,1};
        if (vp.Width>0 && vp.Height>0) {
            MC(p->ctx,RSSetViewports,1,&vp);
            MC(p->ctx,IASetPrimitiveTopology,D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
            MC(p->ctx,VSSetShader,p->vs,NULL,0); MC(p->ctx,PSSetShader,p->ps,NULL,0);
            MC(p->ctx,PSSetSamplers,0,1,&p->sampler);
            MC(p->ctx,PSSetShaderResources,0,1,&p->srv);
            MC(p->ctx,Draw,3,0);
        }
    }
    return MC(p->swap,Present,1,DXGI_PRESENT_DO_NOT_WAIT);
}
#endif
