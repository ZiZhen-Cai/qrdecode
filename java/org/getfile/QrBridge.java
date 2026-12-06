package org.getfile;

import java.io.File;
import java.io.FileInputStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.EnumMap;
import java.util.Map;

/**
 * ZXing 解码桥（反射实现，编译期不依赖 zxing jar）。
 *
 * 背景：pyjnius 在 Android 上只认 p4a 一起编译的类（add_jars 打进独立 dex 的类看不到），
 * 所以本类必须放在 android.add_src 的源码目录里。
 * 类内再用反射找 zxing —— 这里 Class.forName 走的是本类自己的 ClassLoader（app loader），
 * 能找到 dex 里的 zxing。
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

    private volatile String lastError = "";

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

    public String getLastError() {
        return lastError;
    }

    /**
     * 自检：把 zxing 链路（反射）初始化一遍，返回 "ok" 或 "init: <异常>"。
     * 由 Python 在 Android UI 线程预热时调用，用于把「桥本身可用但 zxing 类
     * 缺失」这类问题当场暴露出来。
     */
    public String selfTest() {
        try {
            init();
            return "ok";
        } catch (Throwable t) {
            String m = t.getMessage();
            return "init: " + t.getClass().getSimpleName() + ": " + (m == null ? "" : m);
        }
    }

    /** 灰度字节（Y 平面，长度 w*h）直接解码。 */
    public String decode(byte[] gray, int w, int h) {
        if (gray == null || w <= 0 || h <= 0 || gray.length < w * h) {
            lastError = "bad buffer len=" + (gray == null ? -1 : gray.length)
                    + " need=" + (w * h);
            return null;
        }
        return run(gray, w, h);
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
        return run(buf, w, h);
    }

    private String run(byte[] gray, int w, int h) {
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
            return text == null ? null : text.toString();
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
}
