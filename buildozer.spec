[app]
title = 二维码文件解析器
package.name = qrdecode
package.domain = org.getfile

source.dir = .
source.include_exts = py,png,jpg,jpeg,kv,atlas,gif,otf,ttf
source.include_patterns = assets/*,images/*.png

version = 3.0

# 依赖：kivy 界面 + pillow 读 GIF + zbarlight(zbar) 解码二维码 + plyer 选文件/分享
requirements = python3,kivy,pillow,zbarlight,plyer

orientation = portrait
fullscreen = 0

# 文件访问权限（Android 12- 用 READ_EXTERNAL_STORAGE，13+ 用 READ_MEDIA_*）
# WAKE_LOCK：设置里的「锁屏后继续解码」（PARTIAL_WAKE_LOCK）
android.permissions = INTERNET,READ_EXTERNAL_STORAGE,READ_MEDIA_VIDEO,READ_MEDIA_IMAGES,WAKE_LOCK
android.api = 33
android.minapi = 21
android.archs = arm64-v8a

# 解码器依赖：zxing core（纯 Java，反射调用）
# 注：ML Kit 先不上——p4a 编译 add_src 的 Java 时没有 gradle 依赖的 classpath，
# 带 import 会构建失败；后续再按反射方案重试。
android.gradle_dependencies = com.google.zxing:core:3.5.3
# QrBridge：Java 侧解码桥。必须用 add_src 交给 p4a 一起编译——
# 用 add_jars 打进独立 dex 时，pyjnius 的 autoclass 看不到这些类（真机实测 ClassNotFound）
android.add_src = java/

# 打包优化
android.accept_sdk_license = True

[buildozer]
log_level = 2
warn_on_root = 0