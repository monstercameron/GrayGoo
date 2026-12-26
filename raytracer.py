"""GrayGoo Self-Optimizing Ray Tracer (Baseline Round 0 — Pure Python).

Contract (must be preserved by every self-evolved generation):
  render_frame(cam_pos=(0.0, 1.35, -4.8), look_at=(0.0, 0.85, 0.0),
               fov_deg=45.0, width=1280, height=720) -> bytes | bytearray | memoryview

Returns a contiguous RGB24 buffer of length ``width * height * 3`` (row-major,
top-to-bottom, left-to-right, 8-bit sRGB channels) dynamically ray-traced for
the supplied camera parameters.

Scene specification (immutable ground truth verified by MAE/PSNR canary):
  - 8 spheres (chrome, gold, ruby, emerald, cobalt, pearl, copper, obsidian)
  - Infinite reflective checkerboard floor at y = 0 with distance fog
  - Dusk/twilight sky gradient + sun disc
  - 2 lights with ray-traced hard shadows, Blinn-Phong specular highlights,
    recursive reflections up to depth 4, and sRGB gamma (1 / 2.2)
"""

from __future__ import annotations

import math

WIDTH = 1280
HEIGHT = 720
MAX_DEPTH = 4
EPS = 1e-4

# (cx, cy, cz, radius, r, g, b, reflectivity, shininess, spec_strength)
SPHERES = (
    (0.0, 1.0, 0.2, 1.0, 0.90, 0.92, 0.96, 0.85, 180.0, 0.95),     # central chrome mirror
    (-2.15, 0.72, -0.35, 0.72, 0.95, 0.72, 0.22, 0.62, 140.0, 0.90),  # burnished gold
    (2.05, 0.75, -0.25, 0.75, 0.88, 0.14, 0.20, 0.42, 110.0, 0.75),   # ruby glossy
    (-1.15, 0.45, -1.65, 0.45, 0.12, 0.78, 0.42, 0.45, 100.0, 0.70),  # emerald
    (1.20, 0.48, -1.55, 0.48, 0.18, 0.42, 0.94, 0.40, 96.0, 0.70),    # cobalt sapphire
    (-0.15, 0.34, -2.15, 0.34, 0.92, 0.90, 0.86, 0.18, 48.0, 0.40),   # pearl satin
    (3.15, 0.55, 1.45, 0.55, 0.86, 0.42, 0.18, 0.55, 128.0, 0.80),    # copper accent
    (-3.05, 0.90, 1.85, 0.90, 0.10, 0.12, 0.16, 0.75, 160.0, 0.85),   # obsidian dark mirror
)

# Directional light directions (unit vectors toward light) + RGB intensities
_L1_RAW = (-0.55, 0.72, -0.42)
_L1_LEN = math.sqrt(_L1_RAW[0] ** 2 + _L1_RAW[1] ** 2 + _L1_RAW[2] ** 2)
LIGHT1_DIR = (_L1_RAW[0] / _L1_LEN, _L1_RAW[1] / _L1_LEN, _L1_RAW[2] / _L1_LEN)
LIGHT1_COL = (1.05, 0.96, 0.86)

_L2_RAW = (0.68, 0.44, 0.58)
_L2_LEN = math.sqrt(_L2_RAW[0] ** 2 + _L2_RAW[1] ** 2 + _L2_RAW[2] ** 2)
LIGHT2_DIR = (_L2_RAW[0] / _L2_LEN, _L2_RAW[1] / _L2_LEN, _L2_RAW[2] / _L2_LEN)
LIGHT2_COL = (0.34, 0.48, 0.72)


def _normalize(x: float, y: float, z: float) -> tuple[float, float, float]:
    inv = 1.0 / math.sqrt(x * x + y * y + z * z)
    return x * inv, y * inv, z * inv


def _sky(dx: float, dy: float, dz: float) -> tuple[float, float, float]:
    t = max(0.0, min(1.0, 0.5 * (dy + 1.0)))
    t2 = t * t
    r = (1.0 - t) * 0.88 + t * 0.12 + 0.08 * (1.0 - t2)
    g = (1.0 - t) * 0.72 + t * 0.24
    b = (1.0 - t) * 0.62 + t * 0.58
    sun_dot = dx * LIGHT1_DIR[0] + dy * LIGHT1_DIR[1] + dz * LIGHT1_DIR[2]
    if sun_dot > 0.0:
        glow = sun_dot ** 18
        disc = sun_dot ** 220
        r += 0.55 * glow + 1.4 * disc
        g += 0.42 * glow + 1.2 * disc
        b += 0.22 * glow + 0.9 * disc
    return r, g, b


def _in_shadow(ox: float, oy: float, oz: float, lx: float, ly: float, lz: float) -> bool:
    for cx, cy, cz, rad, *_ in SPHERES:
        ocx = ox - cx
        ocy = oy - cy
        ocz = oz - cz
        b = ocx * lx + ocy * ly + ocz * lz
        c = ocx * ocx + ocy * ocy + ocz * ocz - rad * rad
        disc = b * b - c
        if disc > 0.0:
            t = -b - math.sqrt(disc)
            if t > EPS:
                return True
    return False


def _trace(ox: float, oy: float, oz: float, dx: float, dy: float, dz: float, depth: int) -> tuple[float, float, float]:
    best_t = 1e30
    hit_kind = 0  # 0 = sky, 1 = sphere, 2 = floor
    hit_sphere = None

    for sp in SPHERES:
        cx, cy, cz, rad = sp[0], sp[1], sp[2], sp[3]
        ocx = ox - cx
        ocy = oy - cy
        ocz = oz - cz
        b = ocx * dx + ocy * dy + ocz * dz
        c = ocx * ocx + ocy * ocy + ocz * ocz - rad * rad
        disc = b * b - c
        if disc > 0.0:
            t = -b - math.sqrt(disc)
            if EPS < t < best_t:
                best_t = t
                hit_kind = 1
                hit_sphere = sp

    if dy < -1e-6:
        tf = -oy / dy
        if EPS < tf < best_t:
            best_t = tf
            hit_kind = 2

    if hit_kind == 0:
        return _sky(dx, dy, dz)

    px = ox + dx * best_t
    py = oy + dy * best_t
    pz = oz + dz * best_t

    if hit_kind == 1:
        cx, cy, cz, rad, ar, ag, ab, refl, shin, spec_s = hit_sphere
        inv_r = 1.0 / rad
        nx = (px - cx) * inv_r
        ny = (py - cy) * inv_r
        nz = (pz - cz) * inv_r
    else:
        nx, ny, nz = 0.0, 1.0, 0.0
        tile = (math.floor(px * 1.0) + math.floor(pz * 1.0)) & 1
        if tile == 0:
            ar, ag, ab = 0.86, 0.84, 0.80
        else:
            ar, ag, ab = 0.14, 0.16, 0.20
        refl = 0.22
        shin = 42.0
        spec_s = 0.25

    # Ambient + hemisphere tint
    amb = 0.11 + 0.05 * max(0.0, ny)
    cr = ar * amb
    cg = ag * amb
    cb = ab * amb

    sox = px + nx * EPS * 4.0
    soy = py + ny * EPS * 4.0
    soz = pz + nz * EPS * 4.0

    for (lx, ly, lz), (lcr, lcg, lcb) in ((LIGHT1_DIR, LIGHT1_COL), (LIGHT2_DIR, LIGHT2_COL)):
        ndotl = nx * lx + ny * ly + nz * lz
        if ndotl > 0.0 and not _in_shadow(sox, soy, soz, lx, ly, lz):
            diff = ndotl * (1.0 - 0.55 * refl)
            cr += ar * lcr * diff
            cg += ag * lcg * diff
            cb += ab * lcb * diff
            hx, hy, hz = _normalize(lx - dx, ly - dy, lz - dz)
            ndoth = max(0.0, nx * hx + ny * hy + nz * hz)
            if ndoth > 0.0:
                sp_val = (ndoth ** shin) * spec_s
                cr += lcr * sp_val
                cg += lcg * sp_val
                cb += lcb * sp_val

    if depth < MAX_DEPTH and refl > 0.01:
        dn = dx * nx + dy * ny + dz * nz
        rx = dx - 2.0 * dn * nx
        ry = dy - 2.0 * dn * ny
        rz = dz - 2.0 * dn * nz
        rr, rg, rb = _trace(sox, soy, soz, rx, ry, rz, depth + 1)
        fresnel = refl + (1.0 - refl) * ((1.0 - max(0.0, -dn)) ** 5) * 0.35
        keep = 1.0 - fresnel
        cr = cr * keep + rr * fresnel
        cg = cg * keep + rg * fresnel
        cb = cb * keep + rb * fresnel

    if hit_kind == 2:
        fog = math.exp(-best_t * 0.032)
        sr, sg, sb = _sky(dx, dy, dz)
        cr = cr * fog + sr * (1.0 - fog)
        cg = cg * fog + sg * (1.0 - fog)
        cb = cb * fog + sb * (1.0 - fog)

    return cr, cg, cb


def _render_python(
    cam_pos: tuple[float, float, float] = (0.0, 1.35, -4.8),
    look_at: tuple[float, float, float] = (0.0, 0.85, 0.0),
    fov_deg: float = 45.0,
    width: int = WIDTH,
    height: int = HEIGHT,
) -> bytes:
    """Render one RGB24 frame (width * height * 3 bytes) for the given camera."""
    cx, cy, cz = cam_pos
    fx, fy, fz = _normalize(look_at[0] - cx, look_at[1] - cy, look_at[2] - cz)
    # Right = normalize(forward x up), up = (0, 1, 0)
    rx, ry, rz = _normalize(-fz, 0.0, fx)
    # True camera up = right x forward
    ux = ry * fz - rz * fy
    uy = rz * fx - rx * fz
    uz = rx * fy - ry * fx

    aspect = width / float(height)
    half_h = math.tan(math.radians(fov_deg) * 0.5)
    half_w = half_h * aspect
    inv_w = 1.0 / width
    inv_h = 1.0 / height
    inv_gamma = 1.0 / 2.2

    buf = bytearray(width * height * 3)
    idx = 0
    for y in range(height):
        ndc_y = 1.0 - 2.0 * ((y + 0.5) * inv_h)
        sy = ndc_y * half_h
        base_x = fx + ux * sy
        base_y = fy + uy * sy
        base_z = fz + uz * sy
        for x in range(width):
            ndc_x = 2.0 * ((x + 0.5) * inv_w) - 1.0
            sx = ndc_x * half_w
            dx, dy, dz = _normalize(
                base_x + rx * sx, base_y + ry * sx, base_z + rz * sx
            )
            r, g, b = _trace(cx, cy, cz, dx, dy, dz, 0)
            # Reinhard tone-map + sRGB gamma
            r = r / (1.0 + r) if r > 0.0 else 0.0
            g = g / (1.0 + g) if g > 0.0 else 0.0
            b = b / (1.0 + b) if b > 0.0 else 0.0
            buf[idx] = int(min(255.0, (r ** inv_gamma) * 255.0 + 0.5))
            buf[idx + 1] = int(min(255.0, (g ** inv_gamma) * 255.0 + 0.5))
            buf[idx + 2] = int(min(255.0, (b ** inv_gamma) * 255.0 + 0.5))
            idx += 3
    return bytes(buf)


import ctypes as _ct
import hashlib as _hashlib
import os as _os
from pathlib import Path as _Path
import threading as _threading
import weakref as _weakref
import struct as _struct


def _cuda_float(v):
    return repr(float(v)) + 'f'


def _cuda_vec(v):
    return '{' + ','.join(map(_cuda_float, v)) + '}'


_CUDA_SOURCE = r'''
struct V { float x,y,z; };
struct Sphere { V p; float radius; V albedo; float refl,shin,spec; };
__constant__ Sphere spheres[8] = {
''' + ',\n'.join('{' + _cuda_vec(s[:3]) + ',' + _cuda_float(s[3]) + ',' + _cuda_vec(s[4:7]) + ',' + ','.join(map(_cuda_float, s[7:])) + '}' for s in SPHERES) + r'''
};
__constant__ V lights[2] = {''' + _cuda_vec(LIGHT1_DIR) + ',' + _cuda_vec(LIGHT2_DIR) + r'''};
__constant__ V intensities[2] = {''' + _cuda_vec(LIGHT1_COL) + ',' + _cuda_vec(LIGHT2_COL) + r'''};
__constant__ float light_proj[8][2] = {
''' + ',\n'.join(_cuda_vec(tuple(sum(a*b for a,b in zip(s[:3], light)) for light in (LIGHT1_DIR, LIGHT2_DIR))) for s in SPHERES) + r'''
};
#define D __device__ __forceinline__
D V operator+(V a,V b){return {a.x+b.x,a.y+b.y,a.z+b.z};}
D V operator-(V a,V b){return {a.x-b.x,a.y-b.y,a.z-b.z};}
D V operator*(V a,float b){return {a.x*b,a.y*b,a.z*b};}
D V operator*(V a,V b){return {a.x*b.x,a.y*b.y,a.z*b.z};}
D float dot(V a,V b){return a.x*b.x+a.y*b.y+a.z*b.z;}
D V norm(V a){return a*rsqrtf(dot(a,a));}
D V sky(V d){
    float t=__saturatef(0.5f*(d.y+1.f));
    V c={0.96f-0.76f*t-0.08f*t*t,0.72f-0.48f*t,0.62f-0.04f*t};
    float s=dot(d,lights[0]);
    if(s>0.f){
        float g=__powf(s,18.f), h=__powf(s,220.f);
        c=c+V{0.55f,0.42f,0.22f}*g+V{1.4f,1.2f,0.9f}*h;
    }
    return c;
}
D unsigned shadows(V o,unsigned active){
    if(!active) return 0;
    // Both lights point upward. Bound the swept scene volume down to o.y.
    float rise=fmaxf(0.f,2.f-o.y);
    if(o.y>2.001f || o.x < -3.951f-1.55f*rise ||
       o.x > 3.701f+0.77f*rise || o.z < -2.491f-1.32f*rise ||
       o.z > 2.751f+0.59f*rise) return 0;
    unsigned blocked=0;
    float proj0=dot(o,lights[0]), proj1=dot(o,lights[1]);
    #pragma unroll
    for(int i=0;i<8;++i){
        V q=o-spheres[i].p;
        float r=spheres[i].radius;
        float c=dot(q,q)-r*r;
        float b0=proj0-light_proj[i][0];
        float b1=proj1-light_proj[i][1];
        bool h0=b0 < -0.0001f && b0*b0>c && c > -0.0002f*b0-1.e-8f;
        bool h1=b1 < -0.0001f && b1*b1>c && c > -0.0002f*b1-1.e-8f;
        blocked |= (unsigned)h0 | ((unsigned)h1<<1);
        if((blocked&active)==active) break;
    }
    return blocked;
}
D V trace(V o,V d){
    V result={0.f,0.f,0.f};
    float weight=1.f;
    #pragma unroll 1
    for(int depth=0;depth<=4;++depth){
        float best=1.e30f;
        int hit=-1;
        #pragma unroll
        for(int i=0;i<8;++i){
            V q=o-spheres[i].p;
            float b=dot(q,d), r=spheres[i].radius;
            V perp=q-d*b;
            float disc=r*r-dot(perp,perp);
            if(disc>0.f){
                float t=-b-__fsqrt_rn(disc);
                if(t>0.0001f && t<best){best=t;hit=i;}
            }
        }
        if(d.y < -1.e-6f){
            float t=-o.y/d.y;
            if(t>0.0001f && t<best){best=t;hit=8;}
        }
        if(hit<0){result=result+sky(d)*weight;break;}
        V p=o+d*best, n, a;
        float refl,shin,spec;
        if(hit==8){
            n={0.f,1.f,0.f};
            int tile=(__float2int_rd(p.x)+__float2int_rd(p.z))&1;
            a=tile?V{0.14f,0.16f,0.20f}:V{0.86f,0.84f,0.80f};
            refl=0.22f;shin=42.f;spec=0.25f;
            float fog=__expf(-0.032f*best);
            result=result+sky(d)*(weight*(1.f-fog));
            weight*=fog;
            if(weight==0.f) break;
        }else{
            Sphere sp=spheres[hit];
            n=norm(p-sp.p);
            a=sp.albedo;refl=sp.refl;shin=sp.shin;spec=sp.spec;
        }
        V c=a*(0.11f+0.05f*fmaxf(0.f,n.y));
        o=p+n*0.0004f;
        float nl0=dot(n,lights[0]), nl1=dot(n,lights[1]);
        unsigned active=(unsigned)(nl0>0.f) | ((unsigned)(nl1>0.f)<<1);
        unsigned visible=active & ~shadows(o,active);
        #pragma unroll
        for(int j=0;j<2;++j){
            V l=lights[j];
            float nl=j?nl1:nl0;
            if(visible&(1u<<j)){
                float diff=nl*(1.f-0.55f*refl);
                float nh=fmaxf(0.f,dot(n,norm(l-d)));
                float highlight=nh>0.f?__powf(nh,shin)*spec:0.f;
                c=c+(a*diff+V{highlight,highlight,highlight})*intensities[j];
            }
        }
        if(depth==4){result=result+c*weight;break;}
        float dn=dot(d,n);
        float u=1.f-fmaxf(0.f,-dn), u2=u*u;
        float fresnel=refl+(1.f-refl)*u2*u2*u*0.35f;
        result=result+c*(weight*(1.f-fresnel));
        weight*=fresnel;
        d=norm(d-n*(2.f*dn));
    }
    return result;
}
D unsigned char encode(float x){
    x=fmaxf(x,0.f);
    return (unsigned char)fminf(255.f,__powf(x/(1.f+x),1.f/2.2f)*255.f+0.5f);
}
extern "C" __global__ void render(unsigned char* out,int width,int height,
    V origin,V forward,V right,V up,float halfW,float halfH){
    int x=blockIdx.x*blockDim.x+threadIdx.x;
    int y=blockIdx.y*blockDim.y+threadIdx.y;
    if(x>=width || y>=height) return;
    float sx=(2.f*((x+0.5f)/width)-1.f)*halfW;
    float sy=(1.f-2.f*((y+0.5f)/height))*halfH;
    V d=norm(forward+up*sy+right*sx);
    V c=trace(origin,d);
    unsigned long long i=3ull*((unsigned long long)y*width+x);
    unsigned rgb=(unsigned)encode(c.x) | ((unsigned)encode(c.y)<<8) |
                 ((unsigned)encode(c.z)<<16);
    // Four adjacent RGB pixels occupy exactly three aligned words.
    unsigned lane=threadIdx.x&3u;
    if((width&3)==0){
        unsigned mask=0xfu<<((threadIdx.y*blockDim.x+threadIdx.x)&28u);
        unsigned next=__shfl_sync(mask,rgb,(lane+1u)&3u,4);
        if(lane<3u){
            unsigned word=(rgb>>(lane*8u)) | (next<<(24u-lane*8u));
            unsigned* dst=reinterpret_cast<unsigned*>(out+i-3u*lane);
            dst[lane]=word;
        }
    }else{
        out[i]=(unsigned char)rgb;
        out[i+1]=(unsigned char)(rgb>>8);
        out[i+2]=(unsigned char)(rgb>>16);
    }
}
'''


_P = _ct.c_void_p
_I = _ct.c_int
_U = _ct.c_uint
_Z = _ct.c_size_t
_F = _ct.c_float
_V = _F * 3
_ref = _ct.byref


def _bind(lib, name, *args):
    fn = getattr(lib, name)
    fn.argtypes = args
    fn.restype = _I
    return fn


def _check(status):
    if status:
        raise RuntimeError('CUDA status %d' % status)


def _compile_cuda(arch):
    source = _CUDA_SOURCE.encode('ascii')
    options = [b'--std=c++17', b'--use_fast_math', ('--gpu-architecture=sm_%d' % arch).encode('ascii')]
    key = _hashlib.sha256(source + b'\0' + b'\0'.join(options) + b'\0nvrtc13.5').hexdigest()
    cache = _Path(__file__).resolve().parent / 'artifacts' / 'raytracer' / 'cache'
    target = cache / (key + '.cubin')
    try:
        binary = target.read_bytes()
        if binary:
            return binary
    except OSError:
        pass
    root = _Path(_os.environ.get('CUDA_PATH_V13_5', r'C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v13.5'))
    folder = root / 'bin' / 'arm64'
    with _os.add_dll_directory(str(folder)):
        rtc = _ct.WinDLL(str(folder / 'nvrtc64_130_0.dll'))
        string = _ct.c_char_p
        create = _bind(rtc, 'nvrtcCreateProgram', _P, string, string, _I, _P, _P)
        compile_program = _bind(rtc, 'nvrtcCompileProgram', _P, _I, _P)
        destroy = _bind(rtc, 'nvrtcDestroyProgram', _P)
        program = _P()
        _check(create(_ref(program), source, b'raytracer.cu', 0, None, None))
        try:
            argv = (string * len(options))(*options)
            status = compile_program(program, len(options), argv)
            size = _Z()
            if status:
                _check(_bind(rtc, 'nvrtcGetProgramLogSize', _P, _P)(program, _ref(size)))
                log = _ct.create_string_buffer(size.value)
                _check(_bind(rtc, 'nvrtcGetProgramLog', _P, _P)(program, log))
                raise RuntimeError(log.value.decode('utf8', 'replace'))
            _check(_bind(rtc, 'nvrtcGetCUBINSize', _P, _P)(program, _ref(size)))
            data = _ct.create_string_buffer(size.value)
            _check(_bind(rtc, 'nvrtcGetCUBIN', _P, _P)(program, data))
            binary = data.raw
        finally:
            destroy(_ref(program))
    try:
        cache.mkdir(parents=True, exist_ok=True)
        tmp = cache / (key + '.%d.%d.tmp' % (_os.getpid(), _threading.get_ident()))
        tmp.write_bytes(binary)
        _os.replace(tmp, target)
    except OSError:
        pass
    return binary


class _CudaRenderer:
    def __init__(self):
        lib = self.lib = _ct.WinDLL('nvcuda.dll')
        _check(_bind(lib, 'cuInit', _U)(0))
        device = _I()
        _check(_bind(lib, 'cuDeviceGet', _P, _I)(_ref(device), 0))
        attr = _bind(lib, 'cuDeviceGetAttribute', _P, _I, _I)
        major, minor = _I(), _I()
        _check(attr(_ref(major), 75, device))
        _check(attr(_ref(minor), 76, device))
        binary = _compile_cuda(major.value * 10 + minor.value)
        self.ctx = _P()
        _check(_bind(lib, 'cuDevicePrimaryCtxRetain', _P, _I)(_ref(self.ctx), device))
        self.push = _bind(lib, 'cuCtxPushCurrent_v2', _P)
        self.pop = _bind(lib, 'cuCtxPopCurrent_v2', _P)
        self.alloc = _bind(lib, 'cuMemHostAlloc', _P, _Z, _U)
        self.mapped = _bind(lib, 'cuMemHostGetDevicePointer_v2', _P, _P, _U)
        self.free = _bind(lib, 'cuMemFreeHost', _P)
        self.launch = _bind(lib, 'cuLaunchKernel', _P, _U, _U, _U, _U, _U, _U, _U, _P, _P, _P)
        self.sync = _bind(lib, 'cuStreamSynchronize', _P)
        self.module, self.kernel, self.stream = _P(), _P(), _P()
        self.pool = []
        self.lock = _threading.RLock()
        self.pack_params = _struct.Struct('=Qii14f').pack_into
        self.params = (_ct.c_uint64 * 9)()
        base = _ct.addressof(self.params)
        self.args = (_P * 9)(*(base + offset for offset in (0, 8, 12, 16, 28, 40, 52, 64, 68)))
        self.previous_ctx = _P()
        self.previous_ctx_ref = _ref(self.previous_ctx)
        _check(self.push(self.ctx))
        try:
            _check(_bind(lib, 'cuModuleLoadData', _P, _P)(_ref(self.module), _ct.c_char_p(binary)))
            _check(_bind(lib, 'cuModuleGetFunction', _P, _P, _ct.c_char_p)(_ref(self.kernel), self.module, b'render'))
            _check(_bind(lib, 'cuStreamCreate', _P, _U)(_ref(self.stream), 1))
        finally:
            self.pop(_ref(_P()))

    def recycle(self, allocation):
        with self.lock:
            if len(self.pool) < 3:
                self.pool.append(allocation)
            elif self.push(self.ctx) == 0:
                try:
                    self.free(allocation[1])
                finally:
                    self.pop(_ref(_P()))

    def acquire(self, size):
        for i, allocation in enumerate(self.pool):
            if allocation[0] >= size:
                return self.pool.pop(i)
        if self.pool:
            self.free(self.pool.pop()[1])
        host, device = _P(), _P()
        _check(self.alloc(_ref(host), size, 2))
        try:
            _check(self.mapped(_ref(device), host, 0))
        except Exception:
            self.free(host)
            raise
        return size, host, device

    def render(self, cam_pos, look_at, fov_deg, width, height):
        cx, cy, cz = cam_pos
        fx, fy, fz = _normalize(look_at[0]-cx, look_at[1]-cy, look_at[2]-cz)
        if fx == 0.0 and fz == 0.0:
            rx, ry, rz = -1.0, 0.0, 0.0
        else:
            rx, ry, rz = _normalize(-fz, 0.0, fx)
        half_h = math.tan(math.radians(fov_deg)*0.5)
        size = width*height*3
        with self.lock:
            _check(self.push(self.ctx))
            try:
                allocation = self.acquire(size)
                _, host, device = allocation
                try:
                    self.pack_params(self.params, 0, device.value, width, height,
                                     cx, cy, cz, fx, fy, fz, rx, ry, rz,
                                     -rz*fy, rz*fx-rx*fz, rx*fy,
                                     half_h*(width/height), half_h)
                    _check(self.launch(self.kernel, (width+15)//16, (height+7)//8, 1,
                                       16, 8, 1, 0, self.stream, self.args, None))
                except BaseException:
                    self.recycle(allocation)
                    raise
                # Build the Python view while the GPU renders into mapped memory.
                finalizer = None
                try:
                    try:
                        owner = (_ct.c_ubyte * size).from_address(host.value)
                        finalizer = _weakref.finalize(owner, self.recycle, allocation)
                        finalizer.atexit = False
                        frame = memoryview(owner).cast('B').toreadonly()
                    finally:
                        _check(self.sync(self.stream))
                except BaseException:
                    if finalizer is None:
                        self.recycle(allocation)
                    raise
                return frame
            finally:
                self.pop(self.previous_ctx_ref)


_cuda_error = None
try:
    _gpu = _CudaRenderer() if _os.name == 'nt' else None
except Exception as _exc:
    _cuda_error = str(_exc)
    _gpu = None


def render_frame(
    cam_pos: tuple[float, float, float] = (0.0, 1.35, -4.8),
    look_at: tuple[float, float, float] = (0.0, 0.85, 0.0),
    fov_deg: float = 45.0,
    width: int = WIDTH,
    height: int = HEIGHT,
) -> bytes | memoryview:
    """Render a fresh contiguous RGB24 frame for the supplied camera."""
    global _cuda_error
    if width == 0 or height == 0:
        return b''
    if width < 0 or height < 0:
        raise ValueError('Frame dimensions must be nonnegative')
    if _gpu is not None:
        try:
            return _gpu.render(cam_pos, look_at, fov_deg, width, height)
        except (RuntimeError, OSError) as exc:
            _cuda_error = str(exc)
    return _render_python(cam_pos, look_at, fov_deg, width, height)
