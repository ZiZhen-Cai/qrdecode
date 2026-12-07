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
 * 二维码解码桥（v2.11）。
 *
 * 主力：ML Kit（com.google.mlkit:barcode-scanning）。
 *   真机实测：手机导出的同一帧 PNG，PC 的 zxing-cpp 一次就解出；
 *   zxing-java 在 v33（~4.8px/模块）上 1004 帧只认出 14 帧。
 * 兜底：zxing core（仅当 ML Kit 起不来，界面会提示）。
 *
 * 全部反射：p4a 编译 add_src 的 Java 时 classpath 不含 gradle 依赖 jar。
 * v2.11 关键：用 findMethod（按名 + 参数个数）而不是 getMethod（精确签名），
 *   v2.10 就是死在精确签名上（mlkit=fail:NoSuchMethodException，整段退回 zxing）。
 */
public class QrBridge {
    private static volatile boolean zxInited = false;
    private static Throwable zxInitErr = null;
    private static Constructor<?> srcCtor;
    private static Constructor<?> hbCtor;
    private static Constructor<?> bmpCtor;
    private static Class<?> qrReaderCls;
    private static Method zxDecode;
    private static Method zxGetText;
    private static Object zxHints;

    private static volatile boolean mlInited = false;
    private static Object mlScanner = null;
    private static Method mlProcess;
    private static Method mlFromByteArray;
    private static Method mlGetRawText;
    private static Method mlAwait;
    private static Method mlIsComplete;
    private static Method mlGetResult;
    private static int mlFmtNv21 = 17;
    private static String mlErr = "";

    private static volatile String lastError = "";
    private static volatile String lastMode = "";
    private static volatile int cntMl = 0;
    private static volatile int cntZx = 0;

    public String getLastError() {
        return lastError;
    }

    public String getLastMode() {
        return lastMode;
    }

    public String getStats() {
        return "mlkit=" + cntMl + " zxing=" + cntZx
                + (mlScanner != null ? " (ml可用)" : (" (ml不可用: " + mlErr + ")"));
    }

    private static Method findMethod(Class<?> cls, String name, int argc) {
        Method[] ms;
        try {
            ms = cls.getMethods();
        } catch (Throwable t) {
            return null;
        }
        for (int i = 0; i < ms.length; i++) {
            Method m = ms[i];
            if (m.getName().equals(name) && m.getParameterTypes().length == argc) {
                return m;
            }
        }
        return null;
    }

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
        StringBuilder why = new StringBuilder();
        try {
            Class<?> scanning = Class.forName("com.google.mlkit.vision.barcode.BarcodeScanning");
            Class<?> scannerCls = Class.forName("com.google.mlkit.vision.barcode.BarcodeScanner");
            Class<?> barcode = Class.forName("com.google.mlkit.vision.barcode.common.Barcode");
            Class<?> inputImage = Class.forName("com.google.mlkit.vision.common.InputImage");
            Class<?> taskCls = Class.forName("com.google.android.gms.tasks.Task");

            mlFromByteArray = findMethod(inputImage, "fromByteArray", 5);
            mlProcess = findMethod(scannerCls, "process", 1);
            mlGetRawText = findMethod(barcode, "getRawText", 0);
            mlAwait = findMethod(Class.forName("com.google.android.gms.tasks.Tasks"), "await", 1);
            if (mlAwait == null) {
                mlIsComplete = findMethod(taskCls, "isComplete", 0);
                mlGetResult = findMethod(taskCls, "getResult", 0);
            }
            try {
                mlFmtNv21 = inputImage.getField("IMAGE_FORMAT_NV21").getInt(null);
            } catch (Throwable ignored) {
            }

            Object opts = null;
            try {
                Class<?> builderCls = Class.forName(
                        "com.google.mlkit.vision.barcode.BarcodeScannerOptions$Builder");
                Object builder = builderCls.getConstructor().newInstance();
                int qrFormat = barcode.getField("FORMAT_QR_CODE").getInt(null);
                Method setFmt = findMethod(builderCls, "setBarcodeFormats", 1);
                if (setFmt != null) {
                    setFmt.invoke(builder, (Object) new int[] {qrFormat});
                }
                Method build = findMethod(builderCls, "build", 0);
                if (build != null) {
                    opts = build.invoke(builder);
                }
            } catch (Throwable t) {
                why.append("opts:").append(oneLine(t)).append(";");
            }

            Method getClient = (opts != null) ? findMethod(scanning, "getClient", 1) : null;
            if (getClient != null) {
                mlScanner = getClient.invoke(null, opts);
            } else {
                Method noArg = findMethod(scanning, "getClient", 0);
                if (noArg != null) {
                    mlScanner = noArg.invoke(null);
                }
            }

            if (mlScanner == null) {
                why.append("scanner_null;");
            }
            if (mlFromByteArray == null) {
                why.append("fromByteArray_null;");
            }
            if (mlProcess == null) {
                why.append("process_null;");
            }
            if (mlGetRawText == null) {
                why.append("getRawText_null;");
            }
            if (mlAwait == null && (mlIsComplete == null || mlGetResult == null)) {
                why.append("await_null;");
            }
        } catch (Throwable t) {
            mlScanner = null;
            why.append(oneLine(t));
        }
        if (mlScanner == null) {
            mlErr = why.length() == 0 ? "unknown" : why.toString();
        }
    }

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
        ml = (mlScanner != null) ? "ok" : ("fail:" + mlErr);
        String detail = "zxing=" + zx + " mlkit=" + ml;
        return (mlScanner != null) ? ("ok: " + detail)
                : ((zx.startsWith("ok")) ? ("warn: " + detail) : ("fail: " + detail));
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
        return s.length() > 120 ? s.substring(0, 120) : s;
    }

    public String decode(byte[] gray, int w, int h) {
        if (gray == null || w <= 0 || h <= 0 || gray.length < w * h) {
            lastError = "bad buffer len=" + (gray == null ? -1 : gray.length)
                    + " need=" + (w * h);
            return null;
        }
        String t = mlRun(gray, w, h);
        if (t != null) {
            lastMode = "ml";
            cntMl++;
            return t;
        }
        if (mlScanner != null) {
            return null;
        }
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
            byte[] nv21 = new byte[ySize + ySize / 2];
            System.arraycopy(gray, 0, nv21, 0, ySize);
            Object img = mlFromByteArray.invoke(null, nv21, w, h, 0, mlFmtNv21);
            Object task = mlProcess.invoke(mlScanner, img);
            Object res;
            if (mlAwait != null) {
                res = mlAwait.invoke(null, task);
            } else {
                long deadline = System.currentTimeMillis() + 5000;
                while (!((Boolean) mlIsComplete.invoke(task))) {
                    if (System.currentTimeMillis() > deadline) {
                        lastError = "ml: timeout";
                        return null;
                    }
                    Thread.sleep(2);
                }
                res = mlGetResult.invoke(task);
            }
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
