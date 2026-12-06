package org.getfile;

import java.io.File;
import java.io.FileInputStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.EnumMap;
import java.util.Map;

/**
 * 二维码解码桥（反射实现，编译期零依赖）。
 *
 * 【为什么反射】p4a 编译 android.add_src 的 Java 源码时，classpath 里没有
 * android.gradle_dependencies 的 jar（v3.0 带 import 编译直接构建失败），
 * 所以 zxing 只能反射调用。
 *
 * 【v3.0 解码策略】真机 2.9 日志：3012 帧里 FormatException/ChecksumException 4710 次、
 * 只认出 21 帧，而同一视频 PC 的 zxing-cpp 命中 87% —— 图像本身没问题（解包 APK 与本地
 * 实验都验证过），是 zxing-java 在 ~4.8px/模块 的 v33 码上采样精度不够。
 * 为此逐级尝试，命中即止：
 *   ① 原尺寸 + 无 hints（密集码里 1:1:3:1:1 的假特征点很多，TRY_HARDER 反而可能挑错三连点）
 *   ② 原尺寸 + TRY_HARDER
 *   ③ 2x 最近邻放大 + 无 hints（放大把 GridSampler 的亚像素误差减半）
 *   ④ 2x 最近邻放大 + TRY_HARDER
 * lastMode 记录命中档位，便于诊断。
 */
public class QrBridge {
    private static volatile boolean inited = false;
    private static Throwable initErr = null;
    private static Constructor<?> srcCtor;
    private static Constructor<?> hbCtor;
    private static Constructor<?> bmpCtor;
    private static Class<?> qrReaderCls;
    private static Method decodeMethod;
    private static Method getTextMethod;
    private static Object hints;

    // static：upscale2() 等静态辅助方法也要写诊断信息
    private static volatile String lastError = "";
    private static volatile String lastMode = "";

    public String getLastError() {
        return lastError;
    }

    /** 最近一次成功解码用的档位：zx1 / zx1h / zx2 / zx2h。 */
    public String getLastMode() {
        return lastMode;
    }

    private static synchronized void init() throws Throwable {
        if (inited) {
            return;
        }
        if (initErr != null) {
            throw initErr;
        }
        try {
            Class<?> src = Class.forName("com.google.zxing.PlanarYUVLuminanceSource");
            srcCtor = src.getConstructor(byte[].class, int.class, int.class, int.class,
                    int.class, int.class, int.class, boolean.class);

            Class<?> lum = Class.forName("com.google.zxing.LuminanceSource");
            Class<?> hb = Class.forName("com.google.zxing.common.HybridBinarizer");
            hbCtor = hb.getConstructor(lum);

            Class<?> bin = Class.forName("com.google.zxing.Binarizer");
            Class<?> bmp = Class.forName("com.google.zxing.BinaryBitmap");
            bmpCtor = bmp.getConstructor(bin);

            qrReaderCls = Class.forName("com.google.zxing.qrcode.QRCodeReader");

            Class<?> dht = Class.forName("com.google.zxing.DecodeHintType");
            Map<Object, Object> m = new EnumMap(dht);
            m.put(dht.getField("TRY_HARDER").get(null), Boolean.TRUE);
            try {
                m.put(dht.getField("ALSO_INVERTED").get(null), Boolean.TRUE);
            } catch (Throwable ignored) {
            }
            hints = m;

            decodeMethod = qrReaderCls.getMethod("decode", bmp, Map.class);
            getTextMethod = Class.forName("com.google.zxing.Result").getMethod("getText");
            inited = true;
        } catch (Throwable t) {
            initErr = t;
            throw t;
        }
    }

    /**
     * 自检：初始化 zxing 反射链路，返回 "ok" 或 "init: <异常>"。
     * Python 在 Android UI 线程预热时调用，界面/日志里能直接看到结果。
     */
    public String selfTest() {
        try {
            init();
            return "ok: zxing init ok";
        } catch (Throwable t) {
            Throwable c = (t instanceof InvocationTargetException && t.getCause() != null)
                    ? t.getCause() : t;
            String m = c.getMessage();
            return "init: " + c.getClass().getSimpleName() + ": " + (m == null ? "" : m);
        }
    }

    private static String oneLine(Throwable t) {
        if (t == null) {
            return "null";
        }
        Throwable c = (t instanceof InvocationTargetException && t.getCause() != null)
                ? t.getCause() : t;
        String s = c.getClass().getSimpleName();
        String m = c.getMessage();
        if (m != null && m.length() > 0) {
            s += ": " + m;
        }
        return s.length() > 90 ? s.substring(0, 90) : s;
    }

    /** 灰度字节（Y 平面，长度 w*h）直接解码。 */
    public String decode(byte[] gray, int w, int h) {
        if (gray == null || w <= 0 || h <= 0 || gray.length < w * h) {
            lastError = "bad buffer len=" + (gray == null ? -1 : gray.length)
                    + " need=" + (w * h);
            return null;
        }
        String t = zxRun(gray, w, h, null, "zx1");
        if (t != null) {
            return t;
        }
        t = zxRun(gray, w, h, hints, "zx1h");
        if (t != null) {
            return t;
        }
        if ((long) w * h <= 2600000L) {
            byte[] up = upscale2(gray, w, h);
            if (up != null) {
                t = zxRun(up, w * 2, h * 2, null, "zx2");
                if (t != null) {
                    return t;
                }
                t = zxRun(up, w * 2, h * 2, hints, "zx2h");
                if (t != null) {
                    return t;
                }
            }
        }
        return null;
    }

    /** 同 decode，但由 Java 自己读文件，绕开 pyjnius 的数组转换。 */
    public String decodeFile(String path, int w, int h) {
        File f = new File(path);
        long len = f.length();
        if (len <= 0 || len > Integer.MAX_VALUE) {
            lastError = "bad file";
            return null;
        }
        byte[] buf = new byte[(int) len];
        FileInputStream in = null;
        try {
            in = new FileInputStream(f);
            int off = 0;
            while (off < buf.length) {
                int n = in.read(buf, off, buf.length - off);
                if (n <= 0) {
                    break;
                }
                off += n;
            }
        } catch (Exception e) {
            lastError = "read: " + e;
            return null;
        } finally {
            if (in != null) {
                try {
                    in.close();
                } catch (Exception ignored) {
                }
            }
        }
        return decode(buf, w, h);
    }

    private String zxRun(byte[] gray, int w, int h, Object useHints, String mode) {
        try {
            init();
            Object src = srcCtor.newInstance(gray, w, h, 0, 0, w, h, Boolean.FALSE);
            Object hb = hbCtor.newInstance(src);
            Object bmp = bmpCtor.newInstance(hb);
            Object reader = qrReaderCls.getConstructor().newInstance();
            Object res = decodeMethod.invoke(reader, bmp, useHints);
            if (res == null) {
                lastError = "null result";
                return null;
            }
            Object text = getTextMethod.invoke(res);
            if (text == null) {
                return null;
            }
            lastMode = mode;
            return text.toString();
        } catch (InvocationTargetException e) {
            Throwable cause = e.getCause();
            String name = cause == null ? "?" : cause.getClass().getSimpleName();
            if ("NotFoundException".equals(name)) {
                lastError = "notfound";
            } else {
                lastError = name + ": " + (cause == null ? "" : cause.getMessage());
            }
            return null;
        } catch (Throwable t) {
            lastError = oneLine(t);
            return null;
        }
    }

    /** 2x 最近邻放大：只补采样精度，不引入插值模糊。 */
    private static byte[] upscale2(byte[] src, int w, int h) {
        try {
            int w2 = w * 2;
            byte[] out = new byte[w2 * h * 2];
            for (int y = 0; y < h; y++) {
                int r0 = y * 2 * w2;
                int r1 = r0 + w2;
                int s0 = y * w;
                for (int x = 0; x < w; x++) {
                    byte v = src[s0 + x];
                    int d = r0 + 2 * x;
                    out[d] = v;
                    out[d + 1] = v;
                    out[r1 + 2 * x] = v;
                    out[r1 + 2 * x + 1] = v;
                }
            }
            return out;
        } catch (Throwable t) {
            lastError = "upscale: " + t.getClass().getSimpleName();
            return null;
        }
    }
}
