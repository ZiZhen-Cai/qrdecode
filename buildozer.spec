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
android.api = 34
android.minapi = 21
android.archs = arm64-v8a

# 解码器依赖：
#   com.google.mlkit:barcode-scanning —— ML Kit（Google 工业级二维码解码器，主力）
#   com.google.zxing:core             —— zxing（ML Kit 不可用时的兜底）
# ML Kit 依赖 AndroidX，必须打开 enable_androidx（p4a 会写 useAndroidX + jetifier）
android.enable_androidx = True
android.gradle_dependencies = com.google.mlkit:barcode-scanning:17.3.0,com.google.zxing:core:3.5.3
# QrBridge：Java 侧解码桥。必须用 add_src 交给 p4a 一起编译——
# 用 add_jars 打进独立 dex 时，pyjnius 的 autoclass 看不到这些类（真机实测 ClassNotFound）
android.add_src = java/

# 打包优化
android.accept_sdk_license = True

[buildozer]
log_level = 2
warn_on_root = 0