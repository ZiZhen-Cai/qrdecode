package org.getfile;

import java.io.File;
import java.io.FileInputStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.EnumMap;
import java.util.List;
import java.util.Map;

import com.google.android.gms.tasks.Task;
import com.google.android.gms.tasks.Tasks;
import com.google.mlkit.vision.barcode.BarcodeScanner;
import com.google.mlkit.vision.barcode.BarcodeScannerOptions;
import com.google.mlkit.vision.barcode.BarcodeScanning;
import com.google.mlkit.vision.barcode.common.Barcode;
import com.google.mlkit.vision.common.InputImage;

/**
 * 二维码解码桥（Java 侧）。
 *
 * 两个解码器，按可用性择优：
 *   1) ML Kit（com.google.mlkit:barcode-scanning，Google 工业级实现）—— 主力。
 *      v30+ 高密度码在 ~4.8px/模块 时，zxing-java 的采样误差会让格式信息解不出来
 *      （真机 2.9 实测：3012 帧里 FormatException/ChecksumException 4710 次、只认出 21 帧，
 *      而同一视频 PC 的 zxing-cpp 命中 87%），ML Kit 没有这个问题，且更快。
 *   2) zxing core（反射调用，编译期不依赖 jar）—— ML Kit 不可用时的兜底，
 *      原尺寸失败后再试 2x 最近邻放大（放大能减半 GridSampler 的亚像素误差）。
 *
 * pyjnius 只能调用 p4a 一起编译的类（android.add_src），所以本类必须放在 java/ 源码目录。
 */
public class QrBridge {
    // ---------- zxing（反射） ----------
    private static volatile boolean inited = false;
    private static Throwable initErr = null;
    private static Constructor<?> srcCtor;
    private static Constructor<?> hbCtor;
    private static Constructor<?> bmpCtor;
    private static Class<?> qrReaderCls;
    private static Method decodeMethod;
    private static Method getTextMethod;
    private static Object hints;

    // ---------- ML Kit ----------
    private static volatile boolean mlInited = false;
    private static BarcodeScanner mlScanner = null;
    private static Throwable mlErr = null;

    private volatile String lastError = "";
    private volatile String lastMode = "";

    public String getLastError() {
        return lastError;
    }

    /** 最近一次成功解码用的解码器：ml / zx1 / zx2。 */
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

    private static synchronized void initML() {
        if (mlInited) {
            return;
        }
        mlInited = true;     // 只尝试一次（失败也不再重试，避免每帧都抛）
        try {
            BarcodeScannerOptions opts = new BarcodeScannerOptions.Builder()
                    .setBarcodeFormats(Barcode.FORMAT_QR_CODE)
                    .build();
            mlScanner = BarcodeScanning.getClient(opts);
        } catch (Throwable t) {
            mlErr = t;
            mlScanner = null;
        }
    }

    /**
     * 自检：分别初始化 zxing 反射链路与 ML Kit，返回 "ok: zxing=.. mlkit=.." 或 "fail: .."。
     * Python 在 Android UI 线程预热时调用，界面/日志里能直接看到哪个解码器可用。
     */
    public String selfTest() {
        String zx;
        String ml;
        try {
            init();
            zx = "ok";
        } catch (Throwable t) {
            zx = "fail:" + t.getClass().getSimpleName();
        }
        try {
            initML();
            ml = (mlScanner != null) ? "ok" : ("fail:" + oneLine(mlErr));
        } catch (Throwable t) {
            ml = "fail:" + oneLine(t);
        }
        String detail = "zxing=" + zx + " mlkit=" + ml;
        return (zx.startsWith("ok") || ml.startsWith("ok")) ? ("ok: " + detail)
                : ("fail: " + detail);
    }

    private static String oneLine(Throwable t) {
        if (t == null) {
            return "null";
        }
        String s = t.getClass().getSimpleName();
        String m = t.getMessage();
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
        // 1) ML Kit：主力解码器
        String t = mlRun(gray, w, h);
        if (t != null) {
            lastMode = "ml";
            return t;
        }
        if (mlScanner != null) {
            return null;         // ML Kit 可用就以它为准，不再额外烧 zxing 的时间
        }
        // 2) zxing 兜底：原尺寸 → 2x 放大
        t = zxRun(gray, w, h, "zx1");
        if (t != null) {
            return t;
        }
        if ((long) w * h <= 2600000L) {
            byte[] up = upscale2(gray, w, h);
            if (up != null) {
                t = zxRun(up, w * 2, h * 2, "zx2");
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

    // ==================== ML Kit ====================

    private String mlRun(byte[] gray, int w, int h) {
        initML();
        if (mlScanner == null) {
            return null;
        }
        if ((w & 1) != 0 || (h & 1) != 0) {
            lastError = "ml: odd size " + w + "x" + h;
            return null;
        }
        try {
            int ySize = w * h;
            // NV21 = Y 平面 + 半尺寸 VU；QR 只用亮度，色度填 0 即可
            byte[] nv21 = new byte[ySize + ySize / 2];
            System.arraycopy(gray, 0, nv21, 0, ySize);
            InputImage img = InputImage.fromByteArray(
                    nv21, w, h, 0, InputImage.IMAGE_FORMAT_NV21);
            Task<List<Barcode>> task = mlScanner.process(img);
            List<Barcode> list = Tasks.await(task);
            if (list == null || list.isEmpty()) {
                lastError = "notfound";
                return null;
            }
            for (Barcode b : list) {
                String s = b.getRawText();
                if (s != null && s.length() > 0) {
                    return s;
                }
            }
            lastError = "empty";
            return null;
        } catch (Throwable e) {
            lastError = "ml: " + oneLine(e);
            return null;
        }
    }

    // ==================== zxing（兜底） ====================

    private String zxRun(byte[] gray, int w, int h, String mode) {
        try {
            init();
            Object src = srcCtor.newInstance(gray, w, h, 0, 0, w, h, Boolean.FALSE);
            Object hb = hbCtor.newInstance(src);
            Object bmp = bmpCtor.newInstance(hb);
            Object reader = qrReaderCls.getConstructor().newInstance();
            Object res = decodeMethod.invoke(reader, bmp, hints);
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
            lastError = t.getClass().getSimpleName() + ": " + t.getMessage();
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
