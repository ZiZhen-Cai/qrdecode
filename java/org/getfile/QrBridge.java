package org.getfile;

import java.io.File;
import java.io.FileInputStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.EnumMap;
import java.util.List;
import java.util.Map;

/**
 * 二维码解码桥（Java 侧，v2.10）。
 *
 * 解码器：
 *  1) ML Kit（com.google.mlkit:barcode-scanning）—— 主力。
 *     真机实测：手机导出的同一帧 PNG，PC 的 zxing-cpp 一次就解出；
 *     而 zxing-java 在 v33（~4.8px/模块）上 1004 帧只认出 14 帧，
 *     全是 FormatException/ChecksumException —— GridSampler 采样精度不够，放大 2x 也救不回来。
 *     ML Kit 是 Google 的工业级实现，这类密集码能稳定读出。
 *  2) zxing core —— ML Kit 不可用时的兜底（1x / 1x+TRY_HARDER / 2x / 2x+TRY_HARDER）。
 *
 * 【为什么全部反射】p4a 编译 android.add_src 的 Java 时 classpath 不含
 * android.gradle_dependencies 的 jar，直接 import 会编译失败，所以两个解码器都反射调用。
 *
 * 【坑】static 辅助方法里不能写实例字段（v3.0 的 upscale2 就是这么挂的），
 * 所以 lastError/lastMode/计数器全部是 static。
 */
public class QrBridge {
    // ---------- zxing（反射） ----------
    private static volatile boolean zxInited = false;
    private static Throwable zxInitErr = null;
    private static Constructor<?> srcCtor;
    private static Constructor<?> hbCtor;
    private static Constructor<?> bmpCtor;
    private static Class<?> qrReaderCls;
    private static Method zxDecode;
    private static Method zxGetText;
    private static Object zxHints;

    // ---------- ML Kit（反射） ----------
    private static volatile boolean mlInited = false;
    private static Object mlScanner = null;
    private static Method mlProcess;
    private static Method mlFromByteArray;
    private static Method mlGetRawText;
    private static Method mlAwait;
    private static int mlFmtNv21 = 17;
    private static Throwable mlErr = null;

    // ---------- 统计（static：静态辅助方法也要写） ----------
    private static volatile String lastError = "";
    private static volatile String lastMode = "";
    private static volatile int cntMl = 0;
    private static volatile int cntZx = 0;

    public String getLastError() {
        return lastError;
    }

    /** 最近一次成功解码用的解码器：ml / zx1 / zx1h / zx2 / zx2h。 */
    public String getLastMode() {
        return lastMode;
    }

    /** 成功计数，写进诊断日志用。 */
    public String getStats() {
        return "mlkit=" + cntMl + " zxing=" + cntZx
                + (mlScanner != null ? " (ml可用)" : " (ml不可用)");
    }

    // ==================== 初始化 ====================

    private static synchronized void initZx() throws Throwable {
        if (zxInited) {
            return;
        }
        if (zxInitErr != null) {
            throw zxInitErr;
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
            zxHints = m;

            zxDecode = qrReaderCls.getMethod("decode", bmp, Map.class);
            zxGetText = Class.forName("com.google.zxing.Result").getMethod("getText");
            zxInited = true;
        } catch (Throwable t) {
            zxInitErr = t;
            throw t;
        }
    }

    private static synchronized void initMl() {
        if (mlInited) {
            return;
        }
        mlInited = true;
        try {
            Class<?> scanning = Class.forName("com.google.mlkit.vision.barcode.BarcodeScanning");
            Class<?> scannerCls = Class.forName("com.google.mlkit.vision.barcode.BarcodeScanner");
            Class<?> barcode = Class.forName("com.google.mlkit.vision.barcode.common.Barcode");
            Class<?> optsCls = Class.forName("com.google.mlkit.vision.barcode.BarcodeScannerOptions");
            Class<?> builderCls = Class
                    .forName("com.google.mlkit.vision.barcode.BarcodeScannerOptions$Builder");
            Class<?> inputImage = Class.forName("com.google.mlkit.vision.common.InputImage");
            Class<?> taskCls = Class.forName("com.google.android.gms.tasks.Task");

            Object builder = builderCls.getConstructor().newInstance();
            int qrFormat = barcode.getField("FORMAT_QR_CODE").getInt(null);
            builderCls.getMethod("setBarcodeFormats", int[].class)
                    .invoke(builder, (Object) new int[] {qrFormat});
            Object opts = builderCls.getMethod("build").invoke(builder);

            mlScanner = scanning.getMethod("getClient", optsCls).invoke(null, opts);
            mlProcess = scannerCls.getMethod("process", inputImage);
            mlFromByteArray = inputImage.getMethod("fromByteArray", byte[].class,
                    int.class, int.class, int.class, int.class);
            mlGetRawText = barcode.getMethod("getRawText");
            mlAwait = Class.forName("com.google.android.gms.tasks.Tasks")
                    .getMethod("await", taskCls);
            mlFmtNv21 = inputImage.getField("IMAGE_FORMAT_NV21").getInt(null);
        } catch (Throwable t) {
            mlScanner = null;
            mlErr = t;
        }
    }

    /** 自检：返回 "ok: zxing=.. mlkit=.." 或 "fail: .."。Python 在 UI 线程预热时调用。 */
    public String selfTest() {
        String zx;
        String ml;
        try {
            initZx();
            zx = "ok";
        } catch (Throwable t) {
            zx = "fail:" + oneLine(t);
        }
        initMl();
        ml = (mlScanner != null) ? "ok" : ("fail:" + oneLine(mlErr));
        String detail = "zxing=" + zx + " mlkit=" + ml;
        return (zx.startsWith("ok") || ml.startsWith("ok")) ? ("ok: " + detail)
                : ("fail: " + detail);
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

    // ==================== 对外接口 ====================

    /** 灰度字节（Y 平面，长度 w*h）直接解码。 */
    public String decode(byte[] gray, int w, int h) {
        if (gray == null || w <= 0 || h <= 0 || gray.length < w * h) {
            lastError = "bad buffer len=" + (gray == null ? -1 : gray.length)
                    + " need=" + (w * h);
            return null;
        }
        // 1) ML Kit：主力（每帧一次，native 实现，很快）
        String t = mlRun(gray, w, h);
        if (t != null) {
            lastMode = "ml";
            cntMl++;
            return t;
        }
        if (mlScanner != null) {
            return null;          // ML Kit 可用就以它为准，别再烧 zxing
        }
        // 2) zxing 兜底（ML Kit 不可用时才会走到这里）
        t = zxRun(gray, w, h, null, "zx1");
        if (t != null) {
            cntZx++;
            return t;
        }
        t = zxRun(gray, w, h, zxHints, "zx1h");
        if (t != null) {
            cntZx++;
            return t;
        }
        if ((long) w * h <= 2600000L) {
            byte[] up = upscale2(gray, w, h);
            if (up != null) {
                t = zxRun(up, w * 2, h * 2, null, "zx2");
                if (t != null) {
                    cntZx++;
                    return t;
                }
                t = zxRun(up, w * 2, h * 2, zxHints, "zx2h");
                if (t != null) {
                    cntZx++;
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

    // ==================== ML Kit ====================

    private String mlRun(byte[] gray, int w, int h) {
        initMl();
        if (mlScanner == null) {
            return null;
        }
        if ((w & 1) != 0 || (h & 1) != 0) {
            lastError = "ml: odd size";
            return null;
        }
        try {
            int ySize = w * h;
            // NV21 = Y 平面 + 半尺寸 VU；二维码只用亮度，色度填 0 即可
            byte[] nv21 = new byte[ySize + ySize / 2];
            System.arraycopy(gray, 0, nv21, 0, ySize);
            Object img = mlFromByteArray.invoke(null, nv21, w, h, 0, mlFmtNv21);
            Object task = mlProcess.invoke(mlScanner, img);
            Object res = mlAwait.invoke(null, task);
            if (!(res instanceof List)) {
                lastError = "ml: bad result";
                return null;
            }
            List<?> list = (List<?>) res;
            for (int i = 0; i < list.size(); i++) {
                Object t = mlGetRawText.invoke(list.get(i));
                if (t instanceof String && ((String) t).length() > 0) {
                    return (String) t;
                }
            }
            lastError = "notfound";
            return null;
        } catch (Throwable e) {
            lastError = "ml: " + oneLine(e);
            return null;
        }
    }

    // ==================== zxing（兜底） ====================

    private String zxRun(byte[] gray, int w, int h, Object useHints, String mode) {
        try {
            initZx();
            Object src = srcCtor.newInstance(gray, w, h, 0, 0, w, h, Boolean.FALSE);
            Object hb = hbCtor.newInstance(src);
            Object bmp = bmpCtor.newInstance(hb);
            Object reader = qrReaderCls.getConstructor().newInstance();
            Object res = zxDecode.invoke(reader, bmp, useHints);
            if (res == null) {
                lastError = "null result";
                return null;
            }
            Object text = zxGetText.invoke(res);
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
