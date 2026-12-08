# -*- coding: utf-8 -*-
"""构建前把 main.py 从 v2.11 补到 v2.13（临时脚本，幂等）。

为什么存在：本机到 GitHub 只能走 API 逐文件提交，90KB 的 main.py 一次性上传不便，
所以 Python 侧改动先以“构建前补丁”的形式落地。补丁对已打过的 main.py 自动跳过，
下次全量上传 main.py 后可直接删除本文件。
"""
import hashlib
import io
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(BASE, '..', 'main.py')
REF_BYTES = 91020
if len(sys.argv) > 1:
    PATH = sys.argv[1]          # 便于本地验收：指定待补丁文件
FUNC_PATH = os.path.join(BASE, 'v212_func.txt')
WORKER_PATH = os.path.join(BASE, 'v212_worker.txt')

HEAD_OLD = '# v2.11: 修好 ML Kit 反射初始化（v2.10 实际没启用）+ 关闭过度判重 + 提速'
HEAD_NEW = '# v2.13: 修 ML Kit 绑定（Barcode.getRawValue，非 getRawText）+ 解码器不可用时立即报原因'

CONST_OLD = '# 视频帧 JPEG 质量：QR v20+ 对压缩失真极敏感（85 会把细模块糊掉）\n_JPEG_Q = 92'
CONST_NEW = CONST_OLD + (
    '\n\n# 视频桥接解码（v2.12 主路径）：每 _VIDEO_STRIDE 帧取 1 帧；'
    '\n# _VIDEO_SLOTS 个并行通道（每个通道一个 MediaMetadataRetriever 实例）'
    '\n_VIDEO_STRIDE = 4\n_VIDEO_SLOTS = 3')

DUMP_OLD = "        lines.append('  跳过重复帧: %s' % _ZXING.get('skipped'))"
DUMP_NEW = DUMP_OLD + (
    "\n        if _ZXING.get('video'):"
    "\n            lines.append('  视频取帧: %s' % _ZXING['video'])")

FUNC_ANCHOR = 'def _parallel_worker(recv_conn, send_conn):'
WORKER_START = '        try:\n            used_parallel = False'
WORKER_END = '\n\n            if not rb.is_done():\n                got, total'


def main():
    s = io.open(PATH, encoding='utf-8').read()
    if '_VIDEO_STRIDE' in s and 'decode_video_via_bridge' in s:
        data = s.encode('utf-8')
        print('main.py 已是目标版本，跳过补丁 (bytes=%d sha256=%s)'
              % (len(data), hashlib.sha256(data).hexdigest()))
        return 0

    func = io.open(FUNC_PATH, encoding='utf-8').read().rstrip('\n')
    worker = io.open(WORKER_PATH, encoding='utf-8').read().rstrip('\n')

    if HEAD_OLD not in s:
        print('!! 找不到 v2.11 版本头，main.py 可能已被改动', file=sys.stderr)
        return 1
    s = s.replace(HEAD_OLD, HEAD_NEW, 1)

    if CONST_OLD not in s:
        print('!! 找不到 _JPEG_Q 常量块', file=sys.stderr)
        return 1
    s = s.replace(CONST_OLD, CONST_NEW, 1)

    if FUNC_ANCHOR not in s:
        print('!! 找不到 _parallel_worker 定义', file=sys.stderr)
        return 1
    s = s.replace(FUNC_ANCHOR, func + '\n\n\n' + FUNC_ANCHOR, 1)

    a = s.find(WORKER_START)
    b = s.find(WORKER_END, a)
    if a < 0 or b < 0:
        print('!! 找不到 _decode_worker 的首轮/重扫块', file=sys.stderr)
        return 1
    s = s[:a] + worker + s[b:]

    if DUMP_OLD not in s:
        print('!! 找不到 _dump_debug 的跳过重复帧行', file=sys.stderr)
        return 1
    s = s.replace(DUMP_OLD, DUMP_NEW, 1)

    io.open(PATH, 'w', encoding='utf-8', newline='\n').write(s)
    data = s.encode('utf-8')
    print('patched bytes=%d sha256=%s' % (len(data), hashlib.sha256(data).hexdigest()))
    if len(data) != REF_BYTES:
        # 仅提示：仓库里的 v2.11 与本机复述可能存在个别空白差异
        print('note: 结果字节数与本地参考值不同 (%d != %d)' % (len(data), REF_BYTES))
    for mark in ('_VIDEO_STRIDE = 4', 'decode_video_via_bridge', 'openVideo('):
        if mark not in s:
            print('!! 补丁后缺少标记 ' + mark, file=sys.stderr)
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
