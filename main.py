# -*- coding: utf-8 -*-
# v2.11: 修好 ML Kit 反射初始化（v2.10 实际没启用）+ 关闭过度判重 + 提速
"""
安卓二维码文件解析器（Kivy）

从相册/文件选 GIF 或视频，逐帧解码二维码，按帧协议重组还原文件。

依赖：kivy / pillow / zbarlight / plyer
帧协议（与 PC 端 encode.py 一致）：
  头帧   QRH|<总字节数>|<总帧数>|<crc32>|<md5>|<原始文件名>
  数据帧 QRD|<序号>|<总帧数>|<base64>

v1.1 提速与设置：
  - 识别前降采样（长边 >_MAX_SIDE 的帧先缩小，像素量减 40~60%）
  - 视频帧改内存 JPEG（pyjnius byte[] → Python bytes），去掉临时文件落盘
  - fork 多进程并行识别（_MAX_WORKERS 个 worker 真正吃满多核；
    创建失败/超时/进程退出均自动回退单线程全量重解）
  - 设置卡片：解码时屏幕常亮 / 锁屏后继续解码(PARTIAL_WAKE_LOCK) /
    多核并行开关，本地 settings.json 持久化
"""
import base64
import io
import json
import os
import sys
import threading
import time
import types
import zlib

# zbarlight 内部 `from pkg_resources import get_distribution` 取版本号，
# 但安卓（Python 3.14 + setuptools 新版）没有 pkg_resources，会导致 import 失败并闪退。
try:
    import pkg_resources  # noqa: F401
except ImportError:
    _m = types.ModuleType('pkg_resources')

    class _Dist(object):
        version = '2.4'

    _m.get_distribution = lambda *a, **k: _Dist()
    sys.modules['pkg_resources'] = _m

from PIL import Image
import zbarlight

from kivy.app import App
from kivy.clock import Clock
from kivy.core.text import LabelBase
from kivy.graphics import Color, RoundedRectangle
from kivy.metrics import dp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.label import Label
from kivy.uix.progressbar import ProgressBar
from kivy.uix.switch import Switch
from kivy.utils import get_color_from_hex

_HERE = os.path.dirname(os.path.abspath(__file__))

_META_DURATION = 9
_META_FRAME_COUNT = 32

# 解码时帧的长边上限。v2 帧是 QR v20~v40 的高密度码，缩到 1280 会让
# 单模块只剩 3~6px，zbar 直接读不出（真机实测）；1920 可保住 1080p 原图。
_MAX_SIDE = 1920
# 并行解码 worker 数上限（fork 子进程，真正吃满多核；失败自动回退单线程）
_MAX_WORKERS = 4

# fork 子进程里不能碰 JNI，worker 内只允许 zbar（Python 侧解码器）
_WORKER_MODE = False

# 视频帧 JPEG 质量：QR v20+ 对压缩失真极敏感（85 会把细模块糊掉）
_JPEG_Q = 92


# ==================== 字体 ====================

def _register_fonts():
    """优先用打包进 APK 的中文字体，其次找系统 CJK 字体。"""
    bundled = os.path.join(_HERE, 'NotoSansSC-Regular.otf')
    if os.path.exists(bundled):
        LabelBase.register(name='Roboto', fn_regular=bundled)
        return
    d = '/system/fonts'
    try:
        names = os.listdir(d)
    except Exception:
        return
    keys = ('cjk', 'misans', 'droidsansfallback', 'notosanssc', 'sourcehansans')
    cands = [os.path.join(d, fn) for fn in names
             if fn.lower().endswith(('.ttf', '.otf', '.ttc'))
             and any(k in fn.lower() for k in keys)]
    cands.sort(key=lambda p: (p.lower().endswith('.ttc'), p))
    for p in cands:
        try:
            LabelBase.register(name='Roboto', fn_regular=p)
            return
        except Exception:
            continue


_register_fonts()


# ==================== 配色 ====================

CLR_BG = get_color_from_hex('#12141C')
CLR_CARD = get_color_from_hex('#1E2230')
CLR_PRIMARY = get_color_from_hex('#4A7BF7')
CLR_PRIMARY_D = get_color_from_hex('#3A63D0')
CLR_TEXT = get_color_from_hex('#EEF1F7')
CLR_SUB = get_color_from_hex('#8A93A8')
CLR_OK = get_color_from_hex('#37C08A')
CLR_ERR = get_color_from_hex('#F2555A')

_PICK_REQ = 0x5A5C

# 还原文件的保存位置：公共「下载」目录下的 App 专属子文件夹
_RELATIVE_DIR = 'Download/QRDecode'                    # MediaStore 用
_DISPLAY_DIR = '下载/QRDecode'                          # 界面显示
_DOC_URI = ('content://com.android.externalstorage.documents/document/'
            'primary%3ADownload%2FQRDecode')           # 浏览该目录用


# ==================== 设置持久化 / 电源管理 ====================

_SETTINGS_FILE = 'settings.json'
_DEFAULT_SETTINGS = {'keep_on': True, 'wakelock': False, 'parallel': True}


def _load_settings(app):
    s = dict(_DEFAULT_SETTINGS)
    try:
        with open(os.path.join(app.user_data_dir, _SETTINGS_FILE),
                  'r', encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict):
            for k in s:
                if k in d:
                    s[k] = bool(d[k])
    except Exception:
        pass
    return s


def _save_settings(app, d):
    try:
        with open(os.path.join(app.user_data_dir, _SETTINGS_FILE),
                  'w', encoding='utf-8') as f:
            json.dump(d, f)
    except Exception:
        pass


_UI_RUNNABLES = []   # PythonJavaClass 引用保活（JNI 对象被 GC 会崩）


def _short(s, n=40):
    """异常文本截断（完整异常可达数百字符，会撑爆界面）。"""
    s = str(s or '')
    return s if len(s) <= n else s[:n] + '…'


def _post_to_ui_thread(fn):
    """把可调用对象投递到 Android UI 线程执行。

    关键：Kivy 的主循环跑在 p4a 的 SDL 线程上，**不是** Android UI 线程；
    Window 属性变更（addFlags/setKeepScreenOn）必须在 UI 线程执行，
    否则抛 ViewRootImpl$CalledFromWrongThreadException（v1.2/v1.3 真机实测）。
    """
    try:
        from jnius import autoclass, PythonJavaClass, java_method

        class _UiRunnable(PythonJavaClass):
            __javainterfaces__ = ['java/lang/Runnable']

            @java_method('()V')
            def run(self):
                try:
                    fn()
                except Exception:
                    pass

        activity = autoclass('org.kivy.android.PythonActivity').mActivity
        r = _UiRunnable()
        _UI_RUNNABLES.append(r)
        if len(_UI_RUNNABLES) > 32:
            del _UI_RUNNABLES[:16]
        activity.runOnUiThread(r)
        return True
    except Exception:
        return False


def _keep_screen_on(enable, on_result=None):
    """设置屏幕常亮（自动投递到 Android UI 线程执行）。

    on_result(ok, err) 在 UI 线程回调（可选）。
    优先 Window flags，失败退 decorView.setKeepScreenOn 双保险。
    """

    def _apply():
        ok, err = False, ''
        try:
            from jnius import autoclass
            activity = autoclass('org.kivy.android.PythonActivity').mActivity
            window = activity.getWindow()
            if enable:
                window.addFlags(0x00000080)   # FLAG_KEEP_SCREEN_ON
            else:
                window.clearFlags(0x00000080)
            ok = True
        except Exception as e:
            err = str(e)
        if not ok:
            try:
                from jnius import autoclass
                activity = autoclass('org.kivy.android.PythonActivity').mActivity
                activity.getWindow().getDecorView().setKeepScreenOn(bool(enable))
                ok, err = True, ''
            except Exception as e2:
                err = '%s / %s' % (err or '?', str(e2))
        if on_result:
            try:
                on_result(ok, err)
            except Exception:
                pass

    if not _post_to_ui_thread(_apply):
        if on_result:
            try:
                on_result(False, 'UI 线程投递失败')
            except Exception:
                pass
        return False, 'UI 线程投递失败'
    return True, ''


def _has_wake_lock_permission():
    """检查 APK 是否带 WAKE_LOCK 权限（非 Android 环境视为通过）。"""
    try:
        from jnius import autoclass
        PythonActivity = autoclass('org.kivy.android.PythonActivity')
        return PythonActivity.mActivity.checkSelfPermission(
            'android.permission.WAKE_LOCK') == 0
    except Exception:
        return True


class _WakeLock(object):
    """PARTIAL_WAKE_LOCK：锁屏后保持 CPU 运行，解码线程继续跑。

    说明：这是「够用级」的后台继续方案；彻底后台保活需要前台 Service。
    acquire() 失败不再静默——返回 (ok, err)，由界面显示原因。
    """

    def __init__(self):
        self._wl = None
        self.last_error = ''

    def acquire(self):
        if not _has_wake_lock_permission():
            self.last_error = 'APK 缺少 WAKE_LOCK 权限'
            return False, self.last_error
        try:
            if self._wl is None:
                from jnius import autoclass
                PythonActivity = autoclass('org.kivy.android.PythonActivity')
                Context = autoclass('android.content.Context')
                PowerManager = autoclass('android.os.PowerManager')
                pm = PythonActivity.mActivity.getSystemService(Context.POWER_SERVICE)
                wl = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, 'qrdecode:decode')
                wl.setReferenceCounted(False)
                self._wl = wl
            self._wl.acquire()
            self.last_error = ''
            return True, ''
        except Exception as e:
            self._wl = None
            self.last_error = str(e)
            return False, self.last_error

    def held(self):
        try:
            return self._wl is not None and self._wl.isHeld()
        except Exception:
            return False

    def release(self):
        try:
            if self._wl is not None and self._wl.isHeld():
                self._wl.release()
        except Exception:
            pass


# ==================== 进程资源采样（CPU 使用率展示） ====================
#
# 口径：本进程（含全部线程）+ 并行 fork 子进程的 CPU 时间增量，
# 除以墙钟增量 = 等效占用核数（1.0 表示吃满 1 个核，>1 表示用了多核）。
# - 本进程：Android 官方 Process.getElapsedCpuTime()（无需权限）；
#   桌面回退 os.times()。
# - fork 子进程：尝试读 /proc/<pid>/stat（同 uid 可能被 SELinux 拒绝，
#   失败静默跳过——此时只统计主进程）。

_CLK_TCK = 100
try:
    _CLK_TCK = os.sysconf('SC_CLK_TCK')
except Exception:
    pass

_ACTIVE_POOL_PIDS = []   # 并行解码 fork 子进程 pid 列表（供 CPU 采样读取）


def _cpu_cores():
    try:
        from jnius import autoclass
        return int(autoclass('java.lang.Runtime').getRuntime().availableProcessors())
    except Exception:
        return os.cpu_count() or 1


def _proc_cpu_seconds():
    """本进程累计 CPU 秒数（含全部线程）。"""
    try:
        from jnius import autoclass
        return autoclass('android.os.Process').getElapsedCpuTime() / 1000.0
    except Exception:
        pass
    try:
        t = os.times()
        return float(t[0]) + float(t[1])
    except Exception:
        return 0.0


def _pid_cpu_seconds(pid):
    """读 /proc/<pid>/stat 的 utime+stime（秒）。失败返回 None。"""
    try:
        with open('/proc/%d/stat' % pid, 'rb') as f:
            raw = f.read().decode('ascii', 'ignore')
        after = raw.rsplit(')', 1)[1].split()
        return (int(after[11]) + int(after[12])) / float(_CLK_TCK)
    except Exception:
        return None


def _total_cpu_seconds():
    total = _proc_cpu_seconds()
    for pid in list(_ACTIVE_POOL_PIDS):
        v = _pid_cpu_seconds(pid)
        if v:
            total += v
    return total


def _sys_cpu_snapshot():
    """读 /proc/stat 第一行 cpu 汇总 → (总 jiffies, 空闲 jiffies)。

    注：Android 10+ 起 /proc/stat 被 SELinux 对第三方 App 屏蔽，
    非 root 通常读不到，返回 None（由界面降级展示）。
    """
    try:
        with open('/proc/stat', 'rb') as f:
            parts = f.readline().decode('ascii', 'ignore').split()
        if not parts or parts[0] != 'cpu' or len(parts) < 5:
            return None
        vals = [int(x) for x in parts[1:9]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)   # idle + iowait
        return sum(vals), idle
    except Exception:
        return None


def _sys_loadavg():
    """读 /proc/loadavg 的 1 分钟负载（部分设备可读）。不可读返回 None。"""
    try:
        with open('/proc/loadavg', 'rb') as f:
            return float(f.read().decode('ascii', 'ignore').split()[0])
    except Exception:
        return None


class CpuMeter(object):
    """CPU 占用采样器：cur/peak 单位是「等效核数」。

    同时尽力采集系统级数据（Android 权限受限时自动为 None）：
    sys_pct 系统整体 CPU%（/proc/stat 差分）；sys_load 系统 1 分钟负载。
    """

    def __init__(self):
        self.cores = _cpu_cores()
        self.cur = 0.0
        self.peak = 0.0
        self.sys_pct = None     # 系统整体 CPU %（读得到 /proc/stat 时）
        self.sys_load = None    # 系统 1 分钟负载（读得到 /proc/loadavg 时）
        self.sys_ok = False     # /proc/stat 是否可读（决定界面展示口径）
        self._t = None
        self._cpu = None
        self._sum_cpu = 0.0
        self._sum_t = 0.0
        self._st = None         # /proc/stat 上次快照
        self._si = None

    def sample(self):
        t = time.monotonic()
        cpu = _total_cpu_seconds()
        if self._t is not None:
            dt = t - self._t
            dc = cpu - self._cpu
            if dt > 0.05 and dc >= 0:
                self.cur = dc / dt
                if self.cur > self.peak:
                    self.peak = self.cur
                self._sum_cpu += dc
                self._sum_t += dt
        self._t = t
        self._cpu = cpu
        # 系统级（尽力而为）
        snap = _sys_cpu_snapshot()
        if snap is not None:
            self.sys_ok = True
            if self._st is not None:
                dt2 = snap[0] - self._st
                di = snap[1] - self._si
                if dt2 > 0:
                    self.sys_pct = max(0.0, min(100.0,
                                                (1.0 - di / float(dt2)) * 100.0))
            self._st, self._si = snap
        self.sys_load = _sys_loadavg()

    def avg(self):
        return (self._sum_cpu / self._sum_t) if self._sum_t > 0 else 0.0


# ==================== 帧协议 ====================

def crc32(data):
    return zlib.crc32(data) & 0xFFFFFFFF


# ==================== 协议 v2：LT 喷泉码（与 encode.py / decode.py 严格一致，勿单独修改） ====================

_V2_CHARS = {"L": 4296, "M": 3391, "Q": 2420, "H": 1852}   # v40 字母数字容量
_V2_MASK64 = (1 << 64) - 1
_V2_P53 = 1 << 53


class _V2Rng(object):
    """splitmix64：跨平台跨版本完全确定的伪随机（喷泉码组成必须两端一致）。"""
    __slots__ = ("s",)

    def __init__(self, seed):
        self.s = (int(seed) ^ 0x9E3779B97F4A7C15) & _V2_MASK64

    def next(self):
        self.s = (self.s + 0x9E3779B97F4A7C15) & _V2_MASK64
        z = self.s
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _V2_MASK64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _V2_MASK64
        return z ^ (z >> 31)


def _v2_degree(rng, K):
    """修复帧的 XOR 度数分布（纯整数运算，保证各端一致）。

    度数 = 该帧参与异或的源块数。小度数占比约 2/3 保证剥离解码持续有起点，
    高度数尾（K/12、K/4）保证每个块被足够多的修复帧覆盖
    （丢帧率 p 下块存活率 ≈ 1 - p^(覆盖数)）。
    """
    if K <= 2:
        return max(1, K)
    r = rng.next() >> 11
    P = _V2_P53
    if r < P * 20 // 100:
        return 1
    if r < P * 32 // 100:
        return 2
    if r < P * 41 // 100:
        return 3
    if r < P * 48 // 100:
        return 4
    if r < P * 54 // 100:
        return 5
    if r < P * 59 // 100:
        return 6
    if r < P * 64 // 100:
        return 8
    if r < P * 68 // 100:
        return 10
    if r < P * 72 // 100:
        return 12
    if r < P * 75 // 100:
        return 15
    if r < P * 85 // 100:
        return max(2, K // 12)
    return max(2, K // 4)


def _v2_composition(seed, idx, K):
    """帧 idx 参与哪些源块（idx<K 即系统帧：源块本身）。"""
    if idx < K:
        return (idx,)
    rng = _V2Rng(seed * 1000003 + idx)
    # 度数必须 <= 块数：否则"取 d 个互不相同的块"会死循环（K 很小时必现）
    d = min(_v2_degree(rng, K), K)
    out = []
    seen = set()
    while len(out) < d:
        b = rng.next() % K
        if b not in seen:
            seen.add(b)
            out.append(b)
    return tuple(out)


def _v2_b32(text):
    """base32 解码（帧内不带填充 '='，按 8 字符补齐）。"""
    return base64.b32decode(text + "=" * ((-len(text)) % 8))


def _v2_solve(rows):
    """GF(2) 高斯消元兜底：剥离解码停滞时解剩余线性方程组。

    rows: [(set(未解块下标), int 值)]，每个未知数是一个源块。
    返回 {块下标: int 值}；方程不足/矛盾返回 None。
    只处理小块残余（调用方限制未解块数），代价可忽略。
    """
    work = []
    unknowns = set()
    for comp, val in rows:
        bits = 0
        for b in comp:
            bits |= 1 << b
            unknowns.add(b)
        work.append([bits, val])
    n = len(work)
    pivot = 0
    for col in sorted(unknowns):
        piv = None
        for r in range(pivot, n):
            if (work[r][0] >> col) & 1:
                piv = r
                break
        if piv is None:
            return None                     # 有块无任何方程约束
        work[pivot], work[piv] = work[piv], work[pivot]
        pb, pv = work[pivot]
        for r in range(n):
            if r != pivot and (work[r][0] >> col) & 1:
                work[r][0] ^= pb
                work[r][1] ^= pv
        pivot += 1
    out = {}
    for bits, val in work:
        if bits == 0:
            if val != 0:
                return None                 # 矛盾（帧数据异常）
            continue
        if bits & (bits - 1):               # 剩余多未知数，仍解不出
            return None
        out[bits.bit_length() - 1] = val
    return out


class FountainDecoder(object):
    """LT 喷泉码剥离解码器：任意顺序喂帧，收满 K 块即完成。

    数据帧 QD2:<seed>:<K>:<size>:<crc>:<idx>:<b32payload>
    系统帧（idx<K）直接得源块；修复帧按 _v2_composition 还原组成后做异或消元。
    """

    def __init__(self):
        self.K = None
        self.seed = None
        self.size = None
        self.crc = ""
        self.block_size = 0
        self.blocks = {}        # 已解出源块 idx -> int
        self.symbols = {}       # 未解符号 idx -> [set(剩余组成), int 值]
        self.by_block = {}      # 源块 -> 仍引用它的符号 idx 集合
        self._ids = set()       # 已收帧 idx（去重）

    def feed_frame(self, seed, K, size, crc, idx, payload):
        if self.K is None:
            self.K, self.seed, self.size, self.crc = K, seed, size, crc
        elif self.K != K or self.seed != seed:
            return                       # 不是本次文件的帧
        if idx in self._ids:
            return                       # 重复帧
        self._ids.add(idx)
        try:
            val = int.from_bytes(payload, "little")
        except Exception:
            return
        if not self.block_size:
            self.block_size = len(payload)   # 块尺寸以帧载荷为准（不能由 size/K 反推）
        self._add(idx, _v2_composition(seed, idx, self.K), val)
        if not self.is_done() and self._stalled():
            self._try_ge()

    def _stalled(self):
        """剥离是否停滞：有待解符号但没有任何度 1 入口。"""
        if not self.symbols:
            return False
        for s, _v in self.symbols.values():
            if len(s) == 1:
                return False
        return True

    _GE_MAX_UNKNOWN = 384     # 残余块超过该值不做高斯消元（等更多帧）

    def _try_ge(self):
        """剥离停滞 → GF(2) 高斯消元兜底（残余通常很少，代价可忽略）。

        只接受**全部未知块都解出**的结果：部分解说明方程组仍缺信息，
        此时若清空符号表会丢掉已有方程，导致永远解不完。
        """
        unknown = set()
        for s, _v in self.symbols.values():
            unknown |= s
        if not unknown or len(unknown) > self._GE_MAX_UNKNOWN:
            return
        solved = _v2_solve([(s, v) for s, v in self.symbols.values()])
        if not solved or len(solved) < len(unknown):
            return
        for b, v in solved.items():
            self.blocks[b] = v
        self.symbols.clear()
        self.by_block.clear()

    def _add(self, idx, comp, val):
        pending = []
        for b in comp:
            known = self.blocks.get(b)
            if known is None:
                pending.append(b)
            else:
                val ^= known
        if not pending:
            return                       # 全已知：冗余帧
        if len(pending) == 1:
            self._resolve(pending[0], val)
            return
        self.symbols[idx] = [set(pending), val]
        for b in pending:
            self.by_block.setdefault(b, set()).add(idx)

    def _resolve(self, b, val):
        """解出一个块后做链式消元（迭代，避免深递归）。"""
        stack = [(b, val)]
        while stack:
            b, val = stack.pop()
            if b in self.blocks:
                continue
            self.blocks[b] = val
            for sid in list(self.by_block.pop(b, ())):
                entry = self.symbols.pop(sid, None)
                if entry is None:
                    continue
                s, v = entry
                s.discard(b)
                v ^= val
                if not s:
                    continue
                if len(s) == 1:
                    stack.append((next(iter(s)), v))
                else:
                    self.symbols[sid] = [s, v]

    def received(self):
        return len(self._ids)

    def is_done(self):
        return self.K is not None and len(self.blocks) >= self.K

    def data(self):
        """按源块顺序拼回文件（截断到 size）。未齐抛 ValueError。"""
        if not self.is_done():
            raise ValueError("数据块未收齐（已解 %d/%d 块）"
                             % (len(self.blocks), self.K))
        bs = self.block_size
        out = bytearray()
        for i in range(self.K):
            out += self.blocks[i].to_bytes(bs, "little")
        return bytes(out[:self.size])


def _v2_parse_data(text):
    """QD2:seed:K:size:crc:idx:payload -> tuple 或 None。"""
    try:
        parts = text.split(":")
        if len(parts) != 7 or parts[0] != "QD2":
            return None
        seed, K, size, crc, idx = (int(parts[1]), int(parts[2]), int(parts[3]),
                                   parts[4].upper(), int(parts[5]))
        return seed, K, size, crc, idx, _v2_b32(parts[6])
    except Exception:
        return None


def _v2_parse_header(text):
    """QRH2:seed:K:size:crc:b32(name) -> dict 或 None。"""
    try:
        parts = text.split(":", 5)
        if len(parts) != 6 or parts[0] != "QRH2":
            return None
        try:
            name = _v2_b32(parts[5]).decode("utf-8", "replace")
        except Exception:
            name = ""
        return {"seed": int(parts[1]), "total": int(parts[2]),
                "size": int(parts[3]), "crc": parts[4].upper(),
                "name": name, "md5": None}
    except Exception:
        return None

class Rebuilder(object):
    """双协议聚合：v1(QRH/QRD，必须收齐) + v2(QD2/QRH2，喷泉码可乱序丢帧)。"""

    def __init__(self):
        self.header = None      # v1/v2 头帧信息（含文件名）
        self.chunks = {}        # v1: seq -> bytes
        self.seen = set()
        self.total = None       # v1: 总帧数；v2: 源块数 K
        self.f = FountainDecoder()
        self.v2 = False
        self.frames = 0         # 成功识别出二维码的帧数（诊断用）

    def feed(self, text):
        t = (text or '').strip()
        if t:
            self.frames += 1
        if t.startswith('QD2:'):
            p = _v2_parse_data(t)
            if p:
                self.f.feed_frame(*p)
                self.v2 = True
                self.total = self.f.K
            return
        if t.startswith('QRH2:'):
            h = _v2_parse_header(t)
            if h:
                self.header = h
                self.total = h['total']
            return
        if t.startswith('QRH|'):
            p = t.split('|')
            if len(p) >= 6:
                self.header = {'size': int(p[1]), 'total': int(p[2]),
                               'crc': p[3], 'name': '|'.join(p[5:])}
            else:
                self.header = {'size': int(p[1]), 'total': int(p[2]),
                               'crc': p[3], 'name': '|'.join(p[4:])}
            self.total = self.header['total']
        elif t.startswith('QRD|'):
            q = t.split('|')
            seq = int(q[1])
            self.total = int(q[2])
            if seq not in self.seen:
                try:
                    self.chunks[seq] = base64.b64decode(q[3])
                    self.seen.add(seq)
                except Exception:
                    pass  # 坏帧丢弃，GIF 循环 / 重扫会补上

    def progress(self):
        if self.v2:
            return len(self.f.blocks), (self.f.K or 0)
        if not self.header:
            return 0, '等待头帧…'
        return len(self.seen), self.header['total']

    def is_done(self):
        if self.v2:
            return self.f.is_done()
        return self.header is not None and len(self.seen) >= self.header['total']

    def rebuild(self):
        if self.v2:
            data = self.f.data()
            want = (self.header or {}).get('crc') or self.f.crc
            got = format(crc32(data), '08X')
            if want and got != want.upper():
                raise RuntimeError('CRC32 校验失败')
            name = (self.header or {}).get('name') or 'restored_noheader.bin'
            return data, name
        if not self.header:
            raise RuntimeError('未收到头帧(QRH)')
        miss = [i for i in range(1, self.header['total'] + 1) if i not in self.seen]
        if miss:
            raise RuntimeError('缺失帧: %s' % miss[:20])
        data = b''.join(self.chunks[i]
                        for i in range(1, self.header['total'] + 1))
        c = format(crc32(data), '08x')
        if c != self.header['crc']:
            raise RuntimeError('CRC32 校验失败')
        return data, self.header.get('name', 'restored.bin')


# ==================== 二维码识别 ====================

def _zbar_scan(pil_img, max_side=None):
    """zbar 识别一次（max_side=None 表示用原分辨率）。"""
    try:
        img = pil_img if pil_img.mode in ('L', 'RGB') else pil_img.convert('RGB')
        if max_side:
            m = max(img.size)
            if m > max_side:
                r = max_side / float(m)
                img = img.resize((max(1, int(img.width * r)),
                                  max(1, int(img.height * r))), Image.BILINEAR)
        if img.mode != 'L':
            img = img.convert('L')
        img.load()
        codes = zbarlight.scan_codes('qrcode', img)
    except Exception:
        return None
    return codes[0].decode('utf-8', errors='ignore') if codes else None


_ZXING = {}      # 统计/诊断
_BRIDGE = {}     # QrBridge 实例缓存（必须在带 app classloader 的线程里创建）
_PYZX = {}       # 纯 pyjnius 版 ZXing 兜底（类同样要在 UI 线程预热）

_BRIDGE_CLS = 'org.getfile.QrBridge'

# worker 线程会用到、但必须提前在 UI 线程解析好的 Java 类
# （pyjnius 在普通 Python 线程里无法 FindClass 新的 app 类，见 _jni_warmup 说明）
_PRELOAD_CLASSES = (
    'android.content.Context',
    'android.os.PowerManager',
    'android.provider.MediaStore$Downloads',
    'android.content.ContentValues',
    'android.content.Intent',
    'android.net.Uri',
    'android.graphics.Bitmap',
    'android.graphics.Bitmap$CompressFormat',
    'java.io.ByteArrayOutputStream',
    'java.io.FileOutputStream',
    'java.util.HashMap',
    _BRIDGE_CLS,
)


def _jni_warmup():
    """在 Android UI 线程里预热 JNI（解析类 + 建好解码桥）。

    【2.8 真机根因】pyjnius 的 autoclass 走 JNI `FindClass`，而 FindClass 用的是
    **调用线程**的 ClassLoader。Kivy 的解码跑在 Python 自建线程里（没有 Java 栈帧），
    FindClass 只能落到 boot classloader —— 日志里就是
    `DexPathList[[directory "."], nativeLibraryDirectories=[/system/lib64…]]`。
    于是任何「尚未被 VM 加载过」的 app 类都会 ClassNotFoundException，即使它明明
    就在 APK 里（解包可见 classes4.dex 中的 org/getfile/QrBridge）。
    PythonActivity 之所以能 autoclass，是因为它在启动时已被加载/缓存。
    对策：在 Android UI 线程（真 Java 线程，loader=app PathClassLoader）里先
    解析一次，worker 线程之后只走已缓存的方法 ID，不再做类查找。
    """
    notes = []
    from jnius import autoclass
    for name in _PRELOAD_CLASSES:
        try:
            autoclass(name)
        except Exception as e:
            notes.append('预热失败 %s(%s)' % (_short(name, 34), _short(e, 40)))
    # 1) Java 解码桥（每帧一次 JNI 调用，最快）
    try:
        obj = autoclass(_BRIDGE_CLS)()
        st = str(obj.selfTest())
        notes.append('桥:%s' % _short(st, 240))
        if st.startswith('ok'):
            _BRIDGE['obj'] = obj
            _BRIDGE['via'] = 'ui'
    except Exception as e:
        notes.append('桥失败:%s' % _short('%s: %s' % (type(e).__name__, e), 90))
    # 2) 桥不可用时的兜底：纯 pyjnius 直接调 zxing
    try:
        notes.append('pyzx:%s' % _pyzx_prepare())
    except Exception as e:
        notes.append('pyzx失败:%s' % _short(str(e), 60))
    _BRIDGE['warm'] = ' ｜ '.join(notes)
    return _BRIDGE['warm']


def _pyzx_prepare():
    """预热纯 pyjnius 版 ZXing 链路，返回状态字符串（'ok' 表示可用）。

    只在 QrBridge 用不了时才会被调用；同样必须在 UI 线程里跑。
    """
    if _PYZX.get('state') == 'ok':
        return 'ok'
    from jnius import autoclass
    P = _PYZX
    P['src'] = autoclass('com.google.zxing.PlanarYUVLuminanceSource')
    P['hb'] = autoclass('com.google.zxing.common.HybridBinarizer')
    P['bmp'] = autoclass('com.google.zxing.BinaryBitmap')
    P['reader'] = autoclass('com.google.zxing.qrcode.QRCodeReader')
    # decode() 的返回值类型：不在预热里解析，worker 线程拿不到 proxy（会被当成未知类）
    P['result'] = autoclass('com.google.zxing.Result')
    hints = autoclass('java.util.HashMap')()
    try:
        DHT = autoclass('com.google.zxing.DecodeHintType')
        hints.put(DHT.TRY_HARDER, True)
        try:
            hints.put(DHT.ALSO_INVERTED, True)
        except Exception:
            pass
    except Exception:
        pass
    P['hints'] = hints
    # 自检：4x4 空白图必定 NotFoundException；能抛它就说明 zxing 链路通了
    try:
        P['reader']().decode(
            P['bmp'](P['hb'](P['src'](b'\x00' * 16, 4, 4, 0, 0, 4, 4, False))),
            hints)
        P['state'] = 'ok'
    except Exception as e:
        msg = str(e)
        if 'NotFound' in msg or 'notfound' in msg.lower():
            P['state'] = 'ok'
        else:
            raise RuntimeError(_short(msg, 100))
    return P['state']


def _pyzx_try(data, w, h):
    """纯 pyjnius 解一次（QrBridge 不可用时的兜底路径）。"""
    if _PYZX.get('state') != 'ok':
        return None
    try:
        P = _PYZX
        bb = P['bmp'](P['hb'](P['src'](data, w, h, 0, 0, w, h, False)))
        res = P['reader']().decode(bb, P['hints'])
        text = res.getText() if res is not None else None
        if text:
            _ZXING['ok'] = _ZXING.get('ok', 0) + 1
            _ZXING['py'] = _ZXING.get('py', 0) + 1
        else:
            _zx_note(None, 'nf')
        return text
    except Exception as e:
        _zx_note(e, 'nf' if 'NotFound' in str(e) else 'other')
        return None


def _bridge_via_autoclass():
    """直接 autoclass 构造（仅作预热失败后的兜底：worker 线程里大概率 ClassNotFound）。"""
    from jnius import autoclass
    return autoclass(_BRIDGE_CLS)()


def _bridge_via_loadclass():
    """用 app 自己的 PathClassLoader 加载（能看到 app dex 里的类）。"""
    from jnius import autoclass
    PA = autoclass('org.kivy.android.PythonActivity')
    loader = PA.mActivity.getClassLoader()
    return loader.loadClass(_BRIDGE_CLS).newInstance()


def _bridge_via_system_loader():
    """java.lang.ClassLoader.getSystemClassLoader()（Android 上通常就是 app loader）。"""
    from jnius import autoclass
    CL = autoclass('java.lang.ClassLoader')
    return CL.getSystemClassLoader().loadClass(_BRIDGE_CLS).newInstance()


def _bridge_via_context_loader():
    """当前线程的 ContextClassLoader（p4a 可能设置过）。"""
    from jnius import autoclass
    Thread = autoclass('java.lang.Thread')
    loader = Thread.currentThread().getContextClassLoader()
    if loader is None:
        raise RuntimeError('context classloader is null')
    return loader.loadClass(_BRIDGE_CLS).newInstance()


def _qr_bridge():
    """返回 QrBridge 实例。正常路径是预热（UI 线程）里建好的那个。"""
    if _BRIDGE.get('obj') is not None:
        return _BRIDGE['obj']
    if _BRIDGE.get('off'):
        return None
    # 预热没跑成才会走到这里：在 worker 线程里硬试（大概率 ClassNotFound，留作兜底）
    for via, fn in (('autoclass', _bridge_via_autoclass),
                    ('loadClass', _bridge_via_loadclass),
                    ('systemLoader', _bridge_via_system_loader),
                    ('contextLoader', _bridge_via_context_loader)):
        try:
            obj = fn()
            obj.getLastError()
            _BRIDGE['obj'] = obj
            _BRIDGE['via'] = via
            print('[qrbridge] ready via', via)
            return obj
        except Exception as e:
            msg = '%s: %s' % (type(e).__name__, str(e))
            _BRIDGE.setdefault('errs', {})[via] = msg[:300]
            print('[qrbridge]', via, 'failed:', msg[:160])
    _BRIDGE['off'] = True
    errs = _BRIDGE.get('errs') or {}
    _ZXING['load_err'] = errs.get('autoclass') or errs.get('loadClass') or 'unknown'
    return None


def _zx_note(e, kind='other'):
    """记录异常：kind='nf' 表示「没找到码」，其它算真异常。"""
    try:
        blob = ('%s: %s' % (type(e).__name__, str(e)))[:160]
    except Exception:
        blob = 'Exception'
    if kind == 'nf':
        _ZXING['nf'] = _ZXING.get('nf', 0) + 1
        return
    _ZXING['other'] = _ZXING.get('other', 0) + 1
    errs = _ZXING.setdefault('errs', [])
    if len(errs) < 5:
        errs.append(blob)
        print('[zxing-err]', blob)


def _zxing_status():
    """一行状态：优先显示解码器实际可用性（界面与日志共用）。"""
    warm = str(_BRIDGE.get('warm') or '')
    if _BRIDGE.get('obj') is not None:
        if 'mlkit=ok' in warm:
            return 'ML Kit正常(未识别%d帧)' % _ZXING.get('nf', 0)
        if warm:
            return 'ML Kit不可用，仅 zxing 兜底(识别率低)'
        return 'ZXing正常(未识别%d帧)' % _ZXING.get('nf', 0)
    if _PYZX.get('state') == 'ok':
        return 'ZXing正常(pyjnius兜底)'
    if warm:
        return '解码器不可用(%s)' % _short(warm, 70)
    if _BRIDGE.get('off'):
        return '解码器不可用(%s)' % _short(_ZXING.get('load_err', ''), 50)
    return '解码器预热中…'


def _debug_log(lines):
    """写诊断日志到 App 外部私有目录，方便出问题时取回。"""
    try:
        from jnius import autoclass
        PA = autoclass('org.kivy.android.PythonActivity')
        d = PA.mActivity.getExternalFilesDir(None)
        path = os.path.join(str(d.getAbsolutePath()), 'qrdecode_debug.log')
        with open(path, 'a', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
        return path
    except Exception:
        return None


def _note_bridge_error(bridge):
    """把 Java 桥的 lastError 归类：notfound 记 nf，其它算真异常。"""
    try:
        err = str(bridge.getLastError() or '')
    except Exception:
        err = ''
    if not err or err == 'notfound':
        _zx_note(None, 'nf')
    else:
        _zx_note(RuntimeError(err))


def _zxing_try(pil_img, scale):
    """按指定缩放识别一次；scale>1 时先放大（小模块更易被检测到）。

    优先用 Java 桥 QrBridge（一次 JNI 调用）；桥不可用时走纯 pyjnius 链路。
    """
    img = pil_img if pil_img.mode == 'L' else pil_img.convert('L')
    if scale != 1.0:
        img = img.resize((int(img.width * scale), int(img.height * scale)),
                         Image.LANCZOS)
    w, h = img.size
    data = img.tobytes()
    bridge = _qr_bridge()
    if bridge is not None:
        try:
            text = bridge.decode(data, w, h)
            if text:
                _ZXING['ok'] = _ZXING.get('ok', 0) + 1
                return text
            _note_bridge_error(bridge)
        except Exception as e:
            # 数组传参失败：写临时文件，让 Java 自己读 byte[]
            try:
                from jnius import autoclass
                if not _BRIDGE.get('tmp'):
                    PA = autoclass('org.kivy.android.PythonActivity')
                    d = PA.mActivity.getCacheDir()
                    _BRIDGE['tmp'] = os.path.join(str(d.getAbsolutePath()),
                                                  '_zxing_frame.bin')
                with open(_BRIDGE['tmp'], 'wb') as f:
                    f.write(data)
                text = bridge.decodeFile(_BRIDGE['tmp'], w, h)
                _BRIDGE['via'] = 'file'
                if text:
                    _ZXING['ok'] = _ZXING.get('ok', 0) + 1
                    return text
                _note_bridge_error(bridge)
            except Exception as e2:
                _zx_note(e)
                _zx_note(e2)
        return None          # 桥可用时不再叠纯 pyjnius 解码（省一半开销）
    _qr_bridge()             # 触发一次诊断记录
    return _pyzx_try(data, w, h)


def _zxing_scan(pil_img):
    return _zxing_try(pil_img, 1.0)


def _zxing_crop_try(pil_img, ratio=0.7, scale=2.0):
    """裁中心区域后放大识别：应对「二维码只占画面一小块」的录屏。"""
    try:
        img = pil_img if pil_img.mode == 'L' else pil_img.convert('L')
        w, h = img.size
        cw, ch = int(w * ratio), int(h * ratio)
        box = ((w - cw) // 2, (h - ch) // 2,
               (w - cw) // 2 + cw, (h - ch) // 2 + ch)
        return _zxing_try(img.crop(box), scale)
    except Exception:
        return None


def decode_qr(pil_img, mode='auto'):
    """识别一帧二维码。

    mode='auto'：zbar 降采样 → zbar 原图 → ZXing 兜底（worker 内跳过 ZXing）
    mode='zxing'：直接用 ZXing/ML Kit（二遍重扫用，主进程）
    """
    if mode != 'zxing':
        t = _zbar_scan(pil_img, _MAX_SIDE)
        if t:
            return t
        t = _zbar_scan(pil_img, None)      # 密集码缩小时会丢，原图再试一次
        if t:
            return t
    if _WORKER_MODE:
        return None
    t = _zxing_scan(pil_img)
    if t:
        return t
    if _BRIDGE.get('obj') is not None:
        # Java 桥内部已经做过 ML Kit / zxing 1x / 2x 多档尝试，
        # Python 侧再叠加放大与裁切只会成倍拖慢（v2.10 前的 1.1 帧/秒主因）
        return None
    if _PYZX.get('state') != 'ok':
        return None
    # 桥不可用（预热失败）时的最后一档：放大 + 裁中心重试
    t = _zxing_try(pil_img, 1.5)
    if t:
        return t
    return _zxing_crop_try(pil_img)


# ==================== 帧源（迭代器） ====================
#
# 帧负载统一为两种：
#   ('rgb', (w, h, rgb_bytes))  —— GIF 逐帧
#   ('jpg', jpeg_bytes)         —— 视频帧（Java 侧已降采样 + 内存压缩）
# 识别在主进程（单线程模式）或 fork 子进程（并行模式）中执行。

def _payload_to_image(payload):
    kind, obj = payload
    if kind == 'rgb':
        w, h, data = obj
        return Image.frombytes('RGB', (w, h), data)
    img = Image.open(io.BytesIO(obj))
    # JPEG 走 draft 降采样解码：解码器直接输出灰度（L），并按 1/2^k 档把长边
    # 缩到 <= _MAX_SIDE（PIL 的 DCT 缩放档为 1/1、1/2、1/4、1/8，请求尺寸
    # 必须 <= 源尺寸/2^k 才命中对应档），比「全解码 → resize(L)」快 2~4 倍；
    # 其它格式会忽略 draft。
    try:
        w, h = img.size
        k = 0
        while k < 3 and (max(w, h) >> k) > _MAX_SIDE:
            k += 1
        img.draft('L', (max(1, w >> k), max(1, h >> k)))
    except Exception:
        pass
    return img


def iter_gif_frames(path):
    """逐帧产出 GIF 帧；提前停止时由调用方 close() 生成器以关闭文件。"""
    im = Image.open(path)
    try:
        n = getattr(im, 'n_frames', 1)
        for i in range(n):
            im.seek(i)
            rgb = im.convert('RGB')
            yield i + 1, n, ('rgb', (rgb.width, rgb.height, rgb.tobytes()))
    finally:
        try:
            im.close()
        except Exception:
            pass


def _scale_bitmap(Bitmap, bmp):
    """Java 侧降采样（在 JPEG 压缩之前做，省一半以上的编码/解码开销）。"""
    try:
        w = bmp.getWidth()
        h = bmp.getHeight()
        m = max(w, h)
        if m > _MAX_SIDE:
            r = _MAX_SIDE / float(m)
            small = Bitmap.createScaledBitmap(
                bmp, max(1, int(w * r)), max(1, int(h * r)), True)
            if small is not None:
                return small
    except Exception:
        pass
    return bmp


_JPEG_CLS = {}


def _jpeg_cls():
    """懒加载并缓存 Java 压缩相关类（fork 子进程不会调用到这里）。"""
    if not _JPEG_CLS:
        from jnius import autoclass
        _JPEG_CLS['Bitmap'] = autoclass('android.graphics.Bitmap')
        _JPEG_CLS['CompressFormat'] = autoclass('android.graphics.Bitmap$CompressFormat')
        _JPEG_CLS['BS'] = autoclass('java.io.ByteArrayOutputStream')
        _JPEG_CLS['FOS'] = autoclass('java.io.FileOutputStream')
    return _JPEG_CLS


def _bitmap_to_payload(bmp, path, state):
    """Bitmap → ('jpg', bytes)（Java 侧降采样 + 内存 JPEG）。

    state: {'mem_ok': bool, 'tmp': str|None}，跨帧复用。
    byte[] 转换不可用的机型自动退回临时文件路径。
    """
    if bmp is None:
        return None
    cls = _jpeg_cls()
    try:
        bmp = _scale_bitmap(cls['Bitmap'], bmp)
    except Exception:
        pass
    payload = None
    if state.get('mem_ok', True):
        try:
            baos = cls['BS']()
            bmp.compress(cls['CompressFormat'].JPEG, _JPEG_Q, baos)
            data = baos.toByteArray()
            if not isinstance(data, (bytes, bytearray)) or not data:
                raise TypeError('byte[] 无法转为 Python bytes')
            payload = ('jpg', bytes(data))
            try:
                baos.close()
            except Exception:
                pass
        except Exception:
            state['mem_ok'] = False   # 该机型数组转换受限，整段退回临时文件
    if payload is None:
        if not state.get('tmp'):
            state['tmp'] = '%s_frame_%d.jpg' % (path, threading.get_ident())
        fos = cls['FOS'](state['tmp'])
        try:
            bmp.compress(cls['CompressFormat'].JPEG, _JPEG_Q, fos)
        finally:
            try:
                fos.close()
            except Exception:
                pass
        with open(state['tmp'], 'rb') as f:
            payload = ('jpg', f.read())
    try:
        bmp.recycle()
    except Exception:
        pass
    return payload


def iter_video_frames(path, step=1):
    """逐帧产出视频帧（'jpg' 负载）。step>1 时只取每 step 帧（跳帧解码用）。

    - 帧数可用时逐帧 getFrameAtIndex（API 28+）；退化用
      getFrameAtTime(t, 3=OPTION_CLOSEST)（注意 option=2 是 CLOSEST_SYNC，
      只返回关键帧，会大量漏帧）。
    - Bitmap → Java 侧降采样 → 内存 JPEG（pyjnius 把 byte[] 转 Python bytes），
      不落临时文件；转换不可用的机型自动退回临时文件。
    - 说明：v1.3 曾改成「多线程 + getFramesAtIndex 批量取帧」，真机实测反而
      更慢（多个 MMR 解码会话争抢解码器资源），v1.4 回滚为单线程逐帧。
    """
    from jnius import autoclass
    MMR = autoclass('android.media.MediaMetadataRetriever')
    mmr = MMR()
    mmr.setDataSource(path)
    state = {'mem_ok': True, 'tmp': None}
    step = max(1, int(step or 1))
    try:
        frame_count = 0
        try:
            v = mmr.extractMetadata(_META_FRAME_COUNT)
            if v:
                frame_count = int(v)
        except Exception:
            frame_count = 0
        if frame_count > 0:
            idxs = list(range(0, frame_count, step))
            total = len(idxs)
            for k, i in enumerate(idxs):
                try:
                    bmp = mmr.getFrameAtIndex(i)
                except Exception:
                    bmp = None
                yield k + 1, total, _bitmap_to_payload(bmp, path, state)
        else:
            duration_ms = 0
            try:
                duration_ms = int(mmr.extractMetadata(_META_DURATION) or 0)
            except Exception:
                pass
            step_ms = 100 * step
            total = max(1, duration_ms // step_ms)
            for i in range(total):
                try:
                    bmp = mmr.getFrameAtTime(i * step_ms * 1000, 3)
                except Exception:
                    bmp = None
                yield i + 1, total, _bitmap_to_payload(bmp, path, state)
    finally:
        try:
            mmr.release()
        except Exception:
            pass
        if state.get('tmp'):
            try:
                if os.path.exists(state['tmp']):
                    os.remove(state['tmp'])
            except Exception:
                pass



# ==================== 解码驱动（单线程 / 并行） ====================

# 失败排查用：把重扫阶段的头几帧原样落盘（PNG），方便离线比对画质
_DUMP = {'dir': None, 'n': 0, 'stats': []}


def _debug_dir():
    """App 外部私有目录下的 frames/（导出原图用；失败返回 None）。"""
    try:
        from jnius import autoclass
        PA = autoclass('org.kivy.android.PythonActivity')
        d = PA.mActivity.getExternalFilesDir(None)
        p = os.path.join(str(d.getAbsolutePath()), 'frames')
        os.makedirs(p, exist_ok=True)
        return p
    except Exception:
        return None


def _maybe_dump_frame(img, mode):
    """重扫阶段的前 3 帧：存 PNG + 记录尺寸/极值/均值（诊断画质用）。"""
    if mode != 'zxing' or not _DUMP.get('dir') or _DUMP['n'] >= 3:
        return
    try:
        im = img if img.mode == 'L' else img.convert('L')
        name = 'zx_%d_%dx%d.png' % (_DUMP['n'], im.width, im.height)
        im.save(os.path.join(_DUMP['dir'], name))
        px = im.getdata()
        total = im.width * im.height
        mean = sum(px) / float(total)
        _DUMP['stats'].append('%s ext=%s mean=%.0f' % (name, im.getextrema(), mean))
        _DUMP['n'] += 1
    except Exception:
        pass


def decode_frames_sequential(make_iter, rb, progress_cb, mode='auto',
                            bail_after=None, frame_step=1, dedupe=False):
    """单线程逐帧解码。make_iter 为帧源工厂（调用时才创建帧源）。

    mode='zxing'   二遍重扫用（v2 密集码 zbar 读不出时）
    bail_after     前 N 帧一帧都没识别出来就提前放弃本次扫描（省时间，
                   交给 ZXing 二遍重扫），默认 None=不提前结束
    dedupe         连续重复帧只解一次（GIF 循环播放时有用）
    """
    frame_iter = make_iter()
    processed = 0
    prev_sig = None
    tries = 0
    try:
        for idx, total, payload in frame_iter:
            if rb.is_done():
                break
            # frame_step>1：视频里同一张二维码会连续出现多帧，隔帧扫不丢信息
            if frame_step > 1 and (processed % frame_step) != 0:
                processed += 1
                if progress_cb:
                    progress_cb(idx, total)
                continue
            if payload is not None:
                try:
                    img = _payload_to_image(payload)
                    try:
                        sig = None
                        if dedupe:
                            sig = _frame_sig(img)
                        if dedupe and _sig_close(sig, prev_sig):
                            pass
                        else:
                            prev_sig = sig
                            tries += 1
                            _maybe_dump_frame(img, mode)
                            text = decode_qr(img, mode)
                            if text:
                                rb.feed(text)
                    finally:
                        try:
                            img.close()
                        except Exception:
                            pass
                except Exception:
                    pass
            processed += 1
            if progress_cb:
                progress_cb(idx, total)
            if bail_after and processed >= bail_after and rb.frames == 0:
                break        # 整段一帧都没读出来：别空跑，直接换 ZXing
    finally:
        try:
            frame_iter.close()
        except Exception:
            pass
    _ZXING['tries'] = _ZXING.get('tries', 0) + tries


def _frame_sig(img):
    """16x16 灰度指纹：判「这张码是不是刚解过」（仅 GIF 用）。"""
    try:
        sm = img.resize((16, 16))
        if sm.mode != 'L':
            sm = sm.convert('L')
        return sm.tobytes()
    except Exception:
        return None


def _sig_close(a, b, tol=8):
    """指纹足够接近就算同一帧（JPEG 重编码会让逐字节相同的判重永远失效）。"""
    if a is None or b is None or len(a) != len(b) or not a:
        return False
    total = 0
    limit = tol * len(a)
    for x, y in zip(a, b):
        total += abs(x - y)
        if total > limit:
            return False
    return True


def decode_frames_pipelined(make_iter, rb, progress_cb, mode='zxing', dedupe=False):
    """取帧线程 + 解码线程并行（流水线）。

    取帧走 JNI（MediaMetadataRetriever + JPEG 压缩），解码走 native（ML Kit），
    两者错开跑能让两个核同时干活 —— 单线程时 CPU 只有 5%（0.4/8 核），太浪费。
    """
    import queue
    q = queue.Queue(maxsize=8)
    end = object()
    stop = {'v': False}

    def _producer():
        gen = None
        try:
            gen = make_iter()
            for item in gen:
                if stop['v']:
                    break
                q.put(item)
        except Exception:
            pass
        finally:
            try:
                if gen is not None:
                    gen.close()
            except Exception:
                pass
            q.put(end)

    th = threading.Thread(target=_producer)
    th.daemon = True
    th.start()
    tries = 0
    skipped = 0
    prev = None
    try:
        while True:
            item = q.get()
            if item is end:
                break
            idx, total, payload = item
            if rb.is_done():
                break
            text = None
            if payload is not None:
                try:
                    img = _payload_to_image(payload)
                    try:
                        sig = _frame_sig(img) if dedupe else None
                        if dedupe and _sig_close(sig, prev):
                            skipped += 1
                        else:
                            prev = sig
                            tries += 1
                            _maybe_dump_frame(img, mode)
                            text = decode_qr(img, mode)
                    finally:
                        try:
                            img.close()
                        except Exception:
                            pass
                except Exception:
                    text = None
            if text:
                rb.feed(text)
            if progress_cb:
                progress_cb(idx, total)
    finally:
        stop['v'] = True
        try:                      # 唤醒可能阻塞在 put() 的取帧线程，让它释放 MMR
            while True:
                q.get_nowait()
        except Exception:
            pass
        _ZXING['tries'] = _ZXING.get('tries', 0) + tries
        _ZXING['skipped'] = _ZXING.get('skipped', 0) + skipped


def _parallel_worker(recv_conn, send_conn):
    """并行解码子进程主体（fork 启动；只碰 PIL/zbar，绝不碰 JNI）。"""
    global _WORKER_MODE
    _WORKER_MODE = True
    try:
        while True:
            payload = recv_conn.recv()
            if payload is None:
                break
            text = None
            try:
                img = _payload_to_image(payload)
                try:
                    text = decode_qr(img)
                finally:
                    try:
                        img.close()
                    except Exception:
                        pass
            except Exception:
                text = None
            send_conn.send(text)
    except Exception:
        pass   # 管道关闭 / 进程被终止：安静退出


class _ParallelDecoder(object):
    """fork 多进程并行解码器（仅 Android/POSIX 可用）。

    超时 / 进程死亡都以异常暴露，由调用方回退单线程全量重解。
    """

    FIRST_TIMEOUT = 30.0    # 首帧结果超时（秒）
    RESULT_TIMEOUT = 60.0   # 后续每帧结果超时（秒）

    def __init__(self, workers=_MAX_WORKERS):
        import multiprocessing
        self._ctx = multiprocessing.get_context('fork')
        self._n = max(2, min(workers, self._ctx.cpu_count() or 2))
        self._procs = []
        self._sends = []   # 父进程发任务
        self._recvs = []   # 父进程收结果
        self._rr = 0
        self._send_lock = threading.Lock()   # 多取帧线程并发 send 保护

    @property
    def n(self):
        return self._n

    def start(self):
        try:
            for _ in range(self._n):
                p2c_r, p2c_s = self._ctx.Pipe(duplex=False)
                c2p_r, c2p_s = self._ctx.Pipe(duplex=False)
                p = self._ctx.Process(target=_parallel_worker,
                                      args=(p2c_r, c2p_s), daemon=True)
                p.start()
                try:
                    p2c_r.close()   # 关掉父进程不用的端，保证 EOF 能被感知
                    c2p_s.close()
                except Exception:
                    pass
                self._procs.append(p)
                self._sends.append(p2c_s)
                self._recvs.append(c2p_r)
        except Exception:
            self.shutdown()
            raise

    def send(self, payload):
        # Connection 不支持并发写：多取帧线程下必须串行化
        with self._send_lock:
            self._sends[self._rr % self._n].send(payload)
            self._rr += 1

    def recv_any(self, first):
        from multiprocessing.connection import wait
        timeout = self.FIRST_TIMEOUT if first else self.RESULT_TIMEOUT
        ready = wait(self._recvs, timeout=timeout)
        if not ready:
            raise RuntimeError('并行解码等待结果超时')
        out = []
        for c in ready:
            try:
                out.append(c.recv())
            except (EOFError, OSError) as e:
                raise RuntimeError('并行解码 worker 异常退出: %s' % e)
        return out

    def shutdown(self):
        for s in self._sends:
            try:
                s.send(None)
            except Exception:
                pass
        for p in self._procs:
            try:
                p.join(timeout=0.5)
            except Exception:
                pass
        for p in self._procs:
            try:
                if p.is_alive():
                    p.terminate()
            except Exception:
                pass
        for c in self._recvs + self._sends:
            try:
                c.close()
            except Exception:
                pass


def decode_frames_parallel(make_iter, rb, progress_cb, bail_after=12):
    """并行解码：主进程取帧，多个 fork 子进程并行识别。

    帧之间互相独立（协议按序号重组），乱序返回不影响正确性。
    任一异常向上抛出，调用方回退单线程全量重解。
    make_iter 为帧源工厂——fork worker 须先创建、再创建帧源
    （视频取帧会启动线程，fork 要先于线程创建）。
    """
    global _ACTIVE_POOL_PIDS
    pool = _ParallelDecoder()
    pool.start()
    _ACTIVE_POOL_PIDS = [p.pid for p in pool._procs]   # 供 CPU 采样统计子进程
    frame_iter = None
    in_flight = 0   # 已发未收的帧数
    results = 0
    total = 0
    first = True
    done = False
    try:
        frame_iter = make_iter()
        it = frame_iter
        while not done:
            # 填流水线：在途帧数保持在 worker 数的 4 倍，吸收取帧/解码波动
            while in_flight < 4 * pool.n:
                try:
                    idx, total, payload = next(it)
                except StopIteration:
                    break
                if payload is not None:
                    pool.send(payload)
                    in_flight += 1
            if in_flight == 0:
                break
            texts = pool.recv_any(first)
            first = False
            for text in texts:
                in_flight -= 1
                results += 1
                if text:
                    rb.feed(text)
                if progress_cb and total:
                    progress_cb(results, total)
                if rb.is_done():
                    done = True
                    break
                # 整段一帧都没识别出来（典型：v2 密集码 + zbar）：别空跑完全片
                if bail_after and results >= bail_after and rb.frames == 0:
                    done = True
                    break
    finally:
        if frame_iter is not None:
            try:
                frame_iter.close()
            except Exception:
                pass
        pool.shutdown()
        _ACTIVE_POOL_PIDS = []


# ==================== 自定义控件 ====================

class Card(BoxLayout):
    def __init__(self, bg=None, radius=18, **kw):
        super().__init__(**kw)
        self._bg = bg or CLR_CARD
        with self.canvas.before:
            self._color = Color(*self._bg)
            self._rect = RoundedRectangle(radius=[dp(radius)])
        self.bind(pos=self._sync, size=self._sync)

    def _sync(self, *a):
        self._rect.pos = self.pos
        self._rect.size = self.size


class PrimaryButton(Button):
    def __init__(self, **kw):
        kw.setdefault('background_normal', '')
        kw.setdefault('background_color', (0, 0, 0, 0))
        kw.setdefault('color', (1, 1, 1, 1))
        kw.setdefault('font_size', dp(19))
        kw.setdefault('bold', True)
        super().__init__(**kw)
        with self.canvas.before:
            self._color = Color(*CLR_PRIMARY)
            self._rect = RoundedRectangle(radius=[dp(14)])
        self.bind(pos=self._sync, size=self._sync, state=self._on_state)

    def _sync(self, *a):
        self._rect.pos = self.pos
        self._rect.size = self.size

    def _on_state(self, *a):
        self._color.rgba = CLR_PRIMARY_D if self.state == 'down' else CLR_PRIMARY


class RoundedProgress(ProgressBar):
    def __init__(self, **kw):
        super().__init__(**kw)
        with self.canvas.before:
            Color(*CLR_CARD)
            self._bg_rect = RoundedRectangle(radius=[dp(6)])
        with self.canvas.after:
            self._bar_color = Color(*CLR_PRIMARY)
            self._bar_rect = RoundedRectangle(radius=[dp(6)])
        self.bind(pos=self._sync, size=self._sync, value=self._sync_value)

    def _sync(self, *a):
        self._bg_rect.pos = self.pos
        self._bg_rect.size = self.size
        self._sync_value()

    def _sync_value(self, *a):
        frac = (self.value / self.max) if self.max else 0
        frac = max(0.0, min(1.0, frac))
        self._bar_rect.pos = self.pos
        self._bar_rect.size = (self.width * frac, self.height)


# ==================== 主界面 ====================

class RootWidget(BoxLayout):
    def __init__(self, **kw):
        super().__init__(orientation='vertical', padding=dp(20), spacing=dp(12), **kw)
        self.app = App.get_running_app()
        self._settings = _load_settings(self.app)
        with self.canvas.before:
            Color(*CLR_BG)
            self._bgrect = RoundedRectangle(radius=[0])
        self.bind(pos=self._sync_bg, size=self._sync_bg)

        title = Label(text='二维码文件解析器', size_hint_y=None, height=dp(42),
                      font_size=dp(25), bold=True, color=CLR_TEXT)
        self.add_widget(title)
        subtitle = Label(text='从 GIF / 视频中解码二维码，还原文件',
                         size_hint_y=None, height=dp(26),
                         font_size=dp(13.5), color=CLR_SUB)
        self.add_widget(subtitle)
        self.add_widget(BoxLayout(size_hint_y=None, height=dp(6)))

        self.btn_pick = PrimaryButton(text='选择 GIF / 视频文件', size_hint_y=None,
                                      height=dp(62))
        self.btn_pick.bind(on_press=self.pick_file)
        self.add_widget(self.btn_pick)

        status_card = Card(orientation='vertical', size_hint_y=None, height=dp(252),
                           padding=dp(14), spacing=dp(10))
        self.status = Label(text='等待选择文件…', color=CLR_TEXT,
                            font_size=dp(13.5), halign='left', valign='top')
        self.status.bind(size=lambda s, *a: setattr(s, 'text_size', (s.width, None)))
        status_card.add_widget(self.status)
        self.progress = RoundedProgress(max=100, value=0, size_hint_y=None,
                                        height=dp(12))
        status_card.add_widget(self.progress)
        self.btn_open = Button(text='在文件管理器中查看', size_hint_y=None,
                               height=dp(40), background_normal='',
                               background_color=(0, 0, 0, 0), color=CLR_PRIMARY,
                               font_size=dp(14), bold=True, disabled=True)
        self.btn_open.bind(on_press=self._on_open_folder)
        status_card.add_widget(self.btn_open)
        self.add_widget(status_card)

        tips_card = Card(orientation='vertical', size_hint_y=None, height=dp(104),
                         padding=dp(16), spacing=dp(6))
        tips_card.add_widget(Label(text='使用说明', color=CLR_TEXT, bold=True,
                                   font_size=dp(15), size_hint_y=None, height=dp(24),
                                   halign='left', valign='middle'))
        for line in ('1. 选择含二维码的 GIF 或视频文件',
                     '2. 自动逐帧解码并按协议重组',
                     '3. 还原后文件存到「下载」目录，可点上方查看'):
            lb = Label(text=line, color=CLR_SUB, font_size=dp(13),
                       size_hint_y=None, height=dp(22), halign='left', valign='middle')
            lb.bind(size=lambda s, *a: setattr(s, 'text_size', (s.width, None)))
            tips_card.add_widget(lb)
        self.add_widget(tips_card)

        settings_card = Card(orientation='vertical', size_hint_y=None,
                             height=dp(150), padding=dp(14), spacing=dp(2))
        settings_card.add_widget(Label(
            text='设置', color=CLR_TEXT, bold=True, font_size=dp(15),
            size_hint_y=None, height=dp(24), halign='left', valign='middle'))
        for caption, key in (('解码时保持屏幕常亮', 'keep_on'),
                             ('锁屏后继续解码（唤醒锁）', 'wakelock'),
                             ('多核并行解码（失败自动回退）', 'parallel')):
            row = BoxLayout(size_hint_y=None, height=dp(30), spacing=dp(8))
            lb = Label(text=caption, color=CLR_SUB, font_size=dp(13.5),
                       halign='left', valign='middle')
            lb.bind(size=lambda s, *a: setattr(s, 'text_size', (s.width, None)))
            row.add_widget(lb)
            sw = Switch(active=bool(self._settings.get(key)))
            sw.size_hint_x = None
            sw.width = dp(64)
            sw.bind(active=self._on_setting(key))
            row.add_widget(sw)
            settings_card.add_widget(row)
        self.add_widget(settings_card)

        self.add_widget(BoxLayout())
        self._thread = None
        self._last_path = None
        self._wakelock = _WakeLock()
        # 解码运行统计（_update 在 worker 线程写，_refresh_stats 在主线程读）
        self._busy = False
        self._prog = (0, 0)          # (已处理帧, 总帧)
        self._rb = None              # 当前 Rebuilder（读识别帧数用于诊断）
        self._phase = ''             # 当前扫描阶段（二遍重扫时显示，避免"卡住"错觉）
        self._t_start = 0.0
        self._last_beat = 0.0        # 最近一次帧进展时间
        self._max_gap = 0.0          # 相邻帧最大间隔（锁屏被冻结的证据）
        self._wl_check_t = 0.0       # 唤醒锁自检节流
        self._keep_note = ''         # 屏幕常亮状态（主线程更新）
        self._wl_note = ''           # 唤醒锁状态（worker 线程更新）
        self._cpu = CpuMeter()
        Clock.schedule_interval(self._refresh_stats, 0.5)
        # 稍等界面起来再预热 JNI（UI 线程投递需要 Activity 已在运行）
        Clock.schedule_once(lambda dt: self._warmup_jni(), 0.5)

    def _sync_bg(self, *a):
        self._bgrect.pos = self.pos
        self._bgrect.size = self.size

    def _tmp_dir(self):
        """临时目录（放读取到的源文件与中间帧），用 App 私有目录即可。"""
        d = self.app.user_data_dir
        os.makedirs(d, exist_ok=True)
        return d

    # ---------- 文件选择 ----------

    def pick_file(self, instance):
        self._set_status('正在打开文件选择器…', CLR_SUB)
        try:
            from android import activity as android_activity
            from jnius import autoclass
            Intent = autoclass('android.content.Intent')
            PythonActivity = autoclass('org.kivy.android.PythonActivity')
            intent = Intent(Intent.ACTION_OPEN_DOCUMENT)
            intent.addCategory(Intent.CATEGORY_OPENABLE)
            intent.setType('*/*')
            android_activity.bind(on_activity_result=self._on_activity_result)
            PythonActivity.mActivity.startActivityForResult(intent, _PICK_REQ)
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._set_status('选择器打开失败: %s' % e, CLR_ERR)

    def _on_activity_result(self, request_code, result_code, intent):
        try:
            from android import activity as android_activity
            android_activity.unbind(on_activity_result=self._on_activity_result)
        except Exception:
            pass
        if request_code != _PICK_REQ:
            return
        if result_code != -1:
            Clock.schedule_once(lambda dt: self._set_status('已取消选择', CLR_SUB))
            return
        uri = intent.getData() if intent is not None else None
        if uri is None:
            Clock.schedule_once(lambda dt: self._set_status('未获取到文件', CLR_ERR))
            return
        Clock.schedule_once(lambda dt: self._handle_uri(uri))

    def _handle_uri(self, uri):
        self._set_status('正在读取文件…', CLR_TEXT)
        self.btn_pick.disabled = True
        self.btn_open.disabled = True
        self.progress.value = 0
        t = threading.Thread(target=self._copy_and_decode, args=(uri,))
        t.daemon = True
        t.start()

    def _copy_and_decode(self, uri):
        try:
            local = self._uri_to_file(uri)
        except Exception as e:
            import traceback
            traceback.print_exc()
            msg = '读取文件失败: %s' % e
            Clock.schedule_once(lambda dt: self._fail(msg))
            return
        if not local:
            Clock.schedule_once(lambda dt: self._fail('无法读取所选文件'))
            return
        self._decode_worker(local)

    def _uri_to_file(self, uri):
        from jnius import autoclass
        PythonActivity = autoclass('org.kivy.android.PythonActivity')
        resolver = PythonActivity.mActivity.getContentResolver()

        name = 'input.dat'
        try:
            cursor = resolver.query(uri, None, None, None, None)
            if cursor is not None:
                if cursor.moveToFirst():
                    idx = cursor.getColumnIndex('_display_name')
                    if idx >= 0:
                        v = cursor.getString(idx)
                        if v:
                            name = v
                cursor.close()
        except Exception:
            pass

        name = os.path.basename(name) or 'input.dat'
        d = self._tmp_dir()
        out = os.path.join(d, '_src_' + name)

        pfd = resolver.openFileDescriptor(uri, 'r')
        try:
            fd = pfd.getFd()
            with open(out, 'wb') as f:
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    f.write(chunk)
        finally:
            try:
                pfd.close()
            except Exception:
                pass
        return out

    # ---------- 解码 ----------

    def _on_setting(self, key):
        def _bind(sw, value):
            self._settings[key] = bool(value)
            _save_settings(self.app, self._settings)
        return _bind

    def _apply_power(self, decoding):
        """解码期间按设置加/释放：屏幕常亮（投递 UI 线程）+ 唤醒锁。"""
        s = self._settings
        if s.get('keep_on', True):
            self._do_keep_screen(decoding)
        elif not decoding:
            self._keep_note = ''
        if s.get('wakelock', False):
            if decoding:
                ok, err = self._wakelock.acquire()
                self._wl_note = ('唤醒锁已持有' if ok
                                 else '唤醒锁失败(%s)' % _short(err or '未知'))
            else:
                self._wakelock.release()
                self._wl_note = ''

    def _do_keep_screen(self, enable):
        """常亮设置：自动投递到 Android UI 线程，执行结果回调更新状态。

        注意：Kivy 主线程 ≠ Android UI 线程（p4a 的 Python 跑在 SDL 线程），
        必须经 runOnUiThread 投递，否则抛 CalledFromWrongThreadException
        （v1.2/v1.3 真机实测）。
        """
        def _cb(ok, err):
            if not enable:
                self._keep_note = ''
            elif ok:
                self._keep_note = '屏幕常亮已开启'
            else:
                self._keep_note = '常亮失败(%s)' % _short(err)
        _keep_screen_on(enable, _cb)

    def _decode_worker(self, path):
        Clock.schedule_once(lambda dt: self._set_status(
            '已读取，开始解码: %s' % os.path.basename(path), CLR_TEXT))
        rb = Rebuilder()
        self._rb = rb
        ext = os.path.splitext(str(path))[1].lower()
        if ext == '.gif':
            make_iter = lambda: iter_gif_frames(path)
        else:
            make_iter = lambda: iter_video_frames(path)
        progress = lambda i, n: self._update(i, n)
        # 运行统计初始化（供 _refresh_stats 展示）
        now = time.monotonic()
        self._busy = True
        self._prog = (0, 0)
        self._phase = ''
        self._t_start = now
        self._last_beat = now
        self._max_gap = 0.0
        self._wl_check_t = 0.0
        self._cpu = CpuMeter()
        self._cpu.sample()
        self._apply_power(True)
        try:
            used_parallel = False
            if self._settings.get('parallel', True):
                try:
                    decode_frames_parallel(make_iter, rb, progress)
                    used_parallel = True
                except Exception:
                    import traceback
                    traceback.print_exc()
                    Clock.schedule_once(lambda dt: self._set_status(
                        '并行解码不可用，回退单线程…', CLR_SUB))
            if not used_parallel:
                decode_frames_sequential(make_iter, rb, progress, bail_after=12)

            # 二遍重扫：zbar 对 QR v20+ 密集码几乎读不出（PC 用 zxing 才正常），
            # 这里改用 ML Kit 重扫一遍；JNI 只在主进程可用。
            if not rb.is_done():
                Clock.schedule_once(lambda dt: self._set_status(
                    '常规识别不足，改用 ML Kit 重扫…', CLR_SUB))
                rb2 = Rebuilder()
                self._rb = rb2
                self._set_phase('ML Kit 重扫')
                _DUMP['dir'] = _debug_dir()
                _DUMP['n'] = 0
                _DUMP['stats'] = []
                try:
                    # 录屏里同一张二维码会连播十几帧：跳帧抽样，算力集中在「不同的码」上；
                    # 视频走取帧/解码流水线（取帧线程 + 解码线程，两核并行）
                    if ext == '.gif':
                        decode_frames_sequential(make_iter, rb2, progress,
                                                 mode='zxing', dedupe=False)
                    else:
                        decode_frames_pipelined(
                            lambda: iter_video_frames(path, 5),
                            rb2, progress, mode='zxing', dedupe=False)
                except Exception:
                    import traceback
                    traceback.print_exc()
                if rb2.progress()[0] > rb.progress()[0]:
                    rb = rb2
                    self._rb = rb

            if not rb.is_done():
                got, total = rb.progress()
                hits = getattr(rb, 'frames', 0)
                log = self._dump_debug('解码失败', rb, path)
                tip = _zxing_status() + (('\n诊断日志: ' + log) if log else '')
                Clock.schedule_once(lambda dt: self._fail(
                    '帧未收齐（已解 %s / %s，识别 %s 帧）\n%s'
                    % (got, total, hits, tip)))
                return
            data, name = rb.rebuild()
            where = self._save(data, name)
            self._dump_debug('解码成功', rb, path)
            Clock.schedule_once(lambda dt: self._done(where, name))
        except Exception as e:
            import traceback
            traceback.print_exc()
            msg = str(e)
            Clock.schedule_once(lambda dt: self._fail(msg))
        finally:
            self._busy = False
            self._rb = None
            self._apply_power(False)

    def _dump_debug(self, tag, rb, path):
        """把本次解码的关键诊断写进 App 外部私有目录的日志文件。"""
        lines = ['=== %s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), tag),
                 '源文件: %s' % path,
                 'v2=%s 进度=%s 识别帧=%s' % (getattr(rb, 'v2', None),
                                          rb.progress(), getattr(rb, 'frames', 0)),
                 'ZXing: off=%s via=%s ok=%s 未找到=%s 其他异常=%s 兜底=%s 尝试=%s' % (
                     _BRIDGE.get('off'), _BRIDGE.get('via'),
                     _ZXING.get('ok'), _ZXING.get('nf'),
                     _ZXING.get('other'), _PYZX.get('state'),
                     _ZXING.get('tries'))]
        if _BRIDGE.get('warm'):
            lines.append('  预热(UI线程): %s' % _BRIDGE['warm'])
        for s in (_DUMP.get('stats') or []):
            lines.append('  抽样帧: %s' % s)
        if _DUMP.get('dir'):
            lines.append('  抽样帧目录: %s' % _DUMP['dir'])
        lines.append('  跳过重复帧: %s' % _ZXING.get('skipped'))
        try:
            b = _BRIDGE.get('obj')
            if b is not None:
                lines.append('  解码器统计: %s' % b.getStats())
        except Exception:
            pass
        for k, v in (_BRIDGE.get('errs') or {}).items():
            lines.append('  加载失败[%s]: %s' % (k, v))
        for e in (_ZXING.get('errs') or []):
            lines.append('  异常: ' + e)
        return _debug_log(lines)

    def _warmup_jni(self):
        """启动后立刻在 Android UI 线程预热 JNI（类解析 + 解码桥）。

        这样即使预热失败，界面也能第一时间显示原因，而不是跑了半天才报
        「解码器不可用」。预热必须在真 Java 线程里做，原因见 _jni_warmup() 注释。
        """
        def _job():
            try:
                _jni_warmup()
            except Exception as e:
                _BRIDGE['warm'] = '预热异常: %s' % _short(e, 80)
        if not _post_to_ui_thread(_job):
            _job()          # UI 线程投递不可用时退回当前线程（至少缓存已加载的类）

    def _set_phase(self, name):
        """切换扫描阶段：重置进度基数，界面会显示阶段名。"""
        self._phase = name
        self._prog = (0, 0)

    def _update(self, i, n):
        """worker 线程每条帧进展回调：只写共享数据，界面由 _refresh_stats 定时刷新。"""
        oi, on = self._prog
        if (isinstance(i, int) and isinstance(oi, int)
                and i < oi and n == on):
            i = oi   # 进度只增不减（并行回退等场景也不会让进度条倒退）
        self._prog = (i, n)
        now = time.monotonic()
        if self._last_beat > 0:
            gap = now - self._last_beat
            if gap > self._max_gap:
                self._max_gap = gap
        self._last_beat = now
        # 唤醒锁自愈：开关开着却没持有（首次获取失败 / 被系统回收）就重试
        if self._settings.get('wakelock', False) and now - self._wl_check_t > 5:
            self._wl_check_t = now
            if not self._wakelock.held():
                ok, err = self._wakelock.acquire()
                self._wl_note = ('唤醒锁已持有' if ok
                                 else '唤醒锁失败(%s)' % (err or '未知'))

    def _refresh_stats(self, dt):
        """主线程定时器（0.5s）：解码中刷新进度条与 CPU / 速率 / 电源状态。"""
        if not self._busy:
            return
        self._cpu.sample()
        i, n = self._prog
        if isinstance(n, int) and n > 0 and isinstance(i, int):
            self.progress.value = min(100, i * 100 // n)
        cores = self._cpu.cores or 1
        rate = ''
        if self._t_start and isinstance(i, int) and i:
            el = time.monotonic() - self._t_start
            if el > 0.5:
                rate = '（%.1f 帧/秒）' % (i / el)
        line2 = 'CPU %.0f%%（%.1f/%d核）' % (
            self._cpu.cur * 100.0 / cores, self._cpu.cur, cores)
        if self._cpu.sys_pct is not None:
            line2 += ' ｜ 系统%.0f%%' % self._cpu.sys_pct
        elif self._cpu.sys_load is not None:
            line2 += ' ｜ 负载%.1f' % self._cpu.sys_load
        line2 += ' ｜ 停顿%.1fs' % self._max_gap
        if self._rb is not None:
            line2 += ' ｜ 识别%d帧' % getattr(self._rb, 'frames', 0)
        phase = ('（%s）' % self._phase) if self._phase else ''
        text = '解码中%s… 帧 %s / %s%s\n%s' % (phase, i, n, rate, line2)
        extra = [x for x in (self._keep_note, self._wl_note) if x]
        if self._phase:                     # 重扫时把解码器诊断也带上
            extra.append(_zxing_status())
        if extra:
            text += '\n' + ' ｜ '.join(extra)
        self._set_status(text, CLR_TEXT)

    def _save(self, data, name):
        """保存到公共「下载/QRDecode」目录（MediaStore，Android 10+）。

        失败退回 App 私有目录。返回给界面显示的保存位置描述。
        """
        try:
            from jnius import autoclass
            MediaStoreDownloads = autoclass('android.provider.MediaStore$Downloads')
            ContentValues = autoclass('android.content.ContentValues')
            PythonActivity = autoclass('org.kivy.android.PythonActivity')
            resolver = PythonActivity.mActivity.getContentResolver()

            values = ContentValues()
            values.put('_display_name', name)
            # App 专属子目录：/storage/emulated/0/Download/QRDecode/
            values.put('relative_path', _RELATIVE_DIR)
            uri = resolver.insert(MediaStoreDownloads.EXTERNAL_CONTENT_URI, values)
            if uri is None:
                raise RuntimeError('MediaStore.insert 返回空')
            # 用 fd + Python os.write 写入（避开 pyjnius 的 Java 流/数组问题）
            pfd = resolver.openFileDescriptor(uri, 'w')
            try:
                fd = pfd.getFd()
                mv = memoryview(data)
                off = 0
                while off < len(mv):
                    off += os.write(fd, mv[off:])
            finally:
                try:
                    pfd.close()
                except Exception:
                    pass
            return _DISPLAY_DIR + '/' + name
        except Exception:
            import traceback
            traceback.print_exc()
            d = self._tmp_dir()
            out = os.path.join(d, name)
            with open(out, 'wb') as f:
                f.write(data)
            return out

    def _done(self, where, name):
        self.btn_pick.disabled = False
        self.progress.value = 100
        self._last_path = where
        self.btn_open.disabled = False
        dur = (time.monotonic() - self._t_start) if self._t_start else 0.0
        cores = self._cpu.cores or 1
        avg = self._cpu.avg()
        extra = '用时 %.1fs ｜ 平均应用CPU %.0f%%（%.1f/%d核）' % (
            dur, avg * 100.0 / cores, avg, cores)
        if self._max_gap > 1.0:
            extra += ' ｜ 最长停顿 %.1fs' % self._max_gap
        self._set_status('还原成功：%s\n保存位置：%s\n%s' % (name, where, extra),
                         CLR_OK)

    def _fail(self, msg):
        self.btn_pick.disabled = False
        self.btn_open.disabled = True
        self.progress.value = 0
        self._set_status('失败: %s' % msg, CLR_ERR)

    def _set_status(self, text, color):
        self.status.text = text
        self.status.color = color

    # ---------- 打开文件管理器 ----------

    def _on_open_folder(self, instance):
        self._open_folder()

    def _open_folder(self):
        """打开系统文件管理器并直接进入 App 的「下载/QRDecode」目录。

        用 ACTION_VIEW + SAF 的 document URI（MIME = vnd.android.document/directory）
        直接浏览该目录。注意：
        - `resource/folder` 是第三方约定，系统 DocumentsUI 不认（会弹「打开方式」）；
        - `ACTION_OPEN_DOCUMENT_TREE` 是「选择目录」语义，且 Android 11+ 禁止选中
          Download / Android/data（会提示「无法使用此文件夹」）。
        """
        from jnius import autoclass
        Intent = autoclass('android.content.Intent')
        Uri = autoclass('android.net.Uri')
        PythonActivity = autoclass('org.kivy.android.PythonActivity')
        activity = PythonActivity.mActivity

        # 1) 直接浏览「下载/QRDecode」目录
        try:
            uri = Uri.parse(_DOC_URI)
            intent = Intent(Intent.ACTION_VIEW)
            intent.setDataAndType(uri, 'vnd.android.document/directory')
            activity.startActivity(intent)
            return
        except Exception:
            pass

        # 2) 退化为浏览「下载」目录
        try:
            uri = Uri.parse(
                'content://com.android.externalstorage.documents/document/primary%3ADownload')
            intent = Intent(Intent.ACTION_VIEW)
            intent.setDataAndType(uri, 'vnd.android.document/directory')
            activity.startActivity(intent)
            return
        except Exception:
            pass

        # 3) 兜底：文件管理器的内容选择界面
        try:
            intent = Intent(Intent.ACTION_GET_CONTENT)
            intent.setType('*/*')
            activity.startActivity(intent)
            return
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._set_status('无法打开文件管理器: %s' % e, CLR_ERR)


class QrDecodeApp(App):
    def build(self):
        return RootWidget()


if __name__ == '__main__':
    QrDecodeApp().run()
