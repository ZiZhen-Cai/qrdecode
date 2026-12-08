package org.getfile;

import java.io.File;
import java.io.FileInputStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.EnumMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.TimeUnit;

/**
 * 二维码解码桥（Java 侧，v2.13）。
 *
 * 【v2.13】Barcode 的文本方法叫 getRawValue()，不是 getRawText()（v2.12 真机日志：
 *    mlkit=fail:NoSuchMethodException ...Barcode.getRawText []）。本版所有反射签名
 *    已对照 mlkit 17.3.0 的字节码逐项核对；initMl 逐项绑定、缺哪项报哪项；
 *    selfTest 增加端到端自解码（zxing 现生成一张码 → ML Kit 解 → 比对）。
 *
 * 主力：ML Kit（com.google.mlkit:barcode-scanning，Google 工业级实现，离线模型）。
 * 兜底：zxing core（仅当 ML Kit 起不来；对 v33 密集码识别率极低，界面会提示）。
 *
 * 【v2.12 修的两个硬伤】
 * ① ML Kit 方法绑定：v2.11 用 findMethod(名字+参数个数)，结果匹配到了
 *    `com.google.mlkit.vision.barcode.internal.zzh.process(...)` 这个内部重载，
 *    每帧抛 IllegalArgumentException（真机日志：603 帧全异常、mlkit=0）。
 *    本版一律用 getMethod(精确参数类型)：process(InputImage)、
 *    fromBitmap(Bitmap,int)、fromByteArray(byte[],int,int,int,int)。
 * ② 视频链路下沉到 Java：`openVideo/decodeFrame` 直接在 Java 里
 *    MediaMetadataRetriever 取帧 → Bitmap → InputImage.fromBitmap → ML Kit，
 *    Python 只发 index、收文本。省掉「Bitmap→JPEG→Python bytes→PIL 解码→
 *    再转 bytes→JNI」四次搬运（v2.11 只有 3.1 帧/秒的主因）。
 *    支持多 slot（每个 slot 一个 MMR 实例），Python 多线程并行取帧 + 解码。
 *
 * 【为什么全部反射】p4a 编译 android.add_src 的 Java 时 classpath 不含
 * android.gradle_dependencies 的 jar，直接 import 会编译失败。
 *
 * 【坑】static 辅助方法里不能写实例字段，所以 lastError/lastMode/计数器全 static。
 */
public class QrBridge {
    private static final int MAX_SLOTS = 4;
    private static final String SELF_TEXT = "QRSELFTEST12345";
    private static final Object[] SLOT_LOCKS = new Object[MAX_SLOTS];

    static {
        for (int i = 0; i < MAX_SLOTS; i++) {
            SLOT_LOCKS[i] = new Object();
        }
    }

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
    private static Class<?> inputImageCls;
    private static Class<?> bitmapCls;
    private static Method mlProcess;          // BarcodeScanner.process(InputImage)
    private static Method mlFromBitmap;       // InputImage.fromBitmap(Bitmap,int)
    private static Method mlFromByteArray;    // InputImage.fromByteArray(byte[],int,int,int,int)
    private static Method mlGetRawValue;      // Barcode.getRawValue()
    private static Method mlGetDisplayValue;  // Barcode.getDisplayValue()（兜底）
    private static Method mlAwait;            // Tasks.await(Task)
    private static Method mlAwaitT;           // Tasks.await(Task,long,TimeUnit)
    private static Method mlIsComplete;       // Task.isComplete()
    private static Method mlGetResult;        // Task.getResult()
    private static Method bmpCreateScaled;    // Bitmap.createScaledBitmap(...)
    private static Method bmpGetWidth;
    private static Method bmpGetHeight;
    private static Method bmpRecycle;
    private static int mlFmtNv21 = 17;
    private static String mlErr = "";

    // ---------- 视频（多 slot，每个 slot 一个 MediaMetadataRetriever） ----------
    private static Object[] mmrs = new Object[MAX_SLOTS];
    private static int mmrOpen = 0;
    private static int videoFrames = 0;
    private static double videoFps = 30.0;
    private static Method mmrSetDataSource;
    private static Method mmrExtract;
    private static Method mmrGetAtIndex;    // API 28+；为空则用 getFrameAtTime
    private static Method mmrGetAtTime;
    private static Method mmrRelease;

    // ---------- 统计（static：静态辅助方法也要写） ----------
    private static volatile String lastError = "";
    private static volatile String lastMode = "";
    private static volatile int cntMl = 0;
    private static volatile int cntZx = 0;
    private static volatile int cntFrame = 0;

    public String getLastError() {
        return lastError;
    }

    /** 最近一次成功解码用的解码器：ml / mlv / zx1 / zx2 ... */
    public String getLastMode() {
        return lastMode;
    }

    /** ML Kit 是否可用（Python 决定走桥接视频路径还是老流程）。 */
    public boolean mlReady() {
        initMl();
        return mlScanner != null;
    }

    public int getFrameCount() {
        return videoFrames;
    }

    public String getStats() {
        return "mlkit=" + cntMl + " zxing=" + cntZx + " 取帧=" + cntFrame
                + (mlScanner != null ? " (ml可用)" : (" (ml不可用: " + mlErr + ")"));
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
        StringBuilder why = new StringBuilder();
        try {
            Class<?> scanning = Class.forName("com.google.mlkit.vision.barcode.BarcodeScanning");
            Class<?> scannerCls = Class.forName("com.google.mlkit.vision.barcode.BarcodeScanner");
            Class<?> barcode = Class.forName("com.google.mlkit.vision.barcode.common.Barcode");
            Class<?> taskCls = Class.forName("com.google.android.gms.tasks.Task");
            Class<?> tasksCls = Class.forName("com.google.android.gms.tasks.Tasks");
            inputImageCls = Class.forName("com.google.mlkit.vision.common.InputImage");
            bitmapCls = Class.forName("android.graphics.Bitmap");

            // 逐项绑定（签名已对照 17.3.0 的字节码核对），缺哪一项就记哪一项
            mlProcess = bind(why, "process(InputImage)",
                    scannerCls.getMethod("process", inputImageCls));
            mlFromBitmap = bind(why, "fromBitmap",
                    inputImageCls.getMethod("fromBitmap", bitmapCls, int.class));
            mlFromByteArray = bind(why, "fromByteArray",
                    inputImageCls.getMethod("fromByteArray", byte[].class,
                            int.class, int.class, int.class, int.class));
            try {
                mlGetRawValue = barcode.getMethod("getRawValue");
            } catch (Throwable t) {
                why.append("getRawValue:").append(oneLine(t)).append(";");
            }
            try {
                mlGetDisplayValue = barcode.getMethod("getDisplayValue");
            } catch (Throwable ignored) {
                mlGetDisplayValue = null;
            }
            try {
                mlAwaitT = tasksCls.getMethod("await", taskCls, long.class, TimeUnit.class);
            } catch (Throwable ignored) {
                mlAwaitT = null;
            }
            try {
                mlAwait = tasksCls.getMethod("await", taskCls);
            } catch (Throwable ignored) {
                mlAwait = null;
            }
            if (mlAwait == null && mlAwaitT == null) {
                mlIsComplete = bind(why, "isComplete", taskCls.getMethod("isComplete"));
                mlGetResult = bind(why, "getResult", taskCls.getMethod("getResult"));
            }
            try {
                mlFmtNv21 = inputImageCls.getField("IMAGE_FORMAT_NV21").getInt(null);
            } catch (Throwable ignored) {
            }

            // 只扫二维码：options 构造失败也不致命（退化为全格式）
            Object opts = null;
            try {
                Class<?> builderCls = Class.forName(
                        "com.google.mlkit.vision.barcode.BarcodeScannerOptions$Builder");
                Object builder = builderCls.getConstructor().newInstance();
                int qrFormat = barcode.getField("FORMAT_QR_CODE").getInt(null);
                builderCls.getMethod("setBarcodeFormats", int[].class)
                        .invoke(builder, (Object) new int[] {qrFormat});
                opts = builderCls.getMethod("build").invoke(builder);
            } catch (Throwable t) {
                why.append("opts:").append(oneLine(t)).append(";");
            }

            if (opts != null) {
                mlScanner = scanning.getMethod("getClient",
                        Class.forName("com.google.mlkit.vision.barcode.BarcodeScannerOptions"))
                        .invoke(null, opts);
            } else {
                mlScanner = scanning.getMethod("getClient").invoke(null);
            }

            if (mlScanner == null) {
                why.append("scanner_null;");
            }
            // 必需项缺失 → 视为不可用（原因会原样进日志，不再带病硬跑）
            if (mlProcess == null || mlFromBitmap == null
                    || (mlGetRawValue == null && mlGetDisplayValue == null)
                    || (mlAwait == null && mlAwaitT == null && mlGetResult == null)) {
                mlScanner = null;
                why.append("missing-required;");
            }
        } catch (Throwable t) {
            mlScanner = null;
            why.append(oneLine(t));
        }
        if (mlScanner == null) {
            mlErr = why.length() == 0 ? "unknown" : why.toString();
        }
    }

    private static Method bind(StringBuilder why, String name, Method m) {
        if (m == null) {
            why.append(name).append(":null;");
        }
        return m;
    }

    private static synchronized void initBitmapMethods() {
        if (bmpCreateScaled != null) {
            return;
        }
        try {
            bitmapCls = Class.forName("android.graphics.Bitmap");
            bmpCreateScaled = bitmapCls.getMethod("createScaledBitmap",
                    bitmapCls, int.class, int.class, boolean.class);
            bmpGetWidth = bitmapCls.getMethod("getWidth");
            bmpGetHeight = bitmapCls.getMethod("getHeight");
            bmpRecycle = bitmapCls.getMethod("recycle");
        } catch (Throwable t) {
            lastError = "bitmap: " + oneLine(t);
        }
    }

    /**
     * 自检：初始化 zxing / ML Kit 并绑定视频相关方法，返回
     * "ok: zxing=ok mlkit=ok process=InputImage" 之类的可读串。
     */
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
        initBitmapMethods();
        ml = (mlScanner != null) ? "ok" : ("fail:" + mlErr);
        String self = "skip";
        if (mlScanner != null) {
            // 自解码放子线程：Tasks.await 不允许在 Android 主线程调用
            final String[] res = new String[] {"timeout"};
            Thread th = new Thread(new Runnable() {
                @Override
                public void run() {
                    res[0] = selfDecode();
                }
            });
            th.start();
            try {
                th.join(2500);   // 预热跑在 Android UI 线程，不能久等（ANR）
            } catch (InterruptedException ignored) {
            }
            self = res[0];
        }
        String detail = "zxing=" + zx + " mlkit=" + ml + " self=" + self;
        return (mlScanner != null) ? ("ok: " + detail)
                : ((zx.startsWith("ok")) ? ("warn: " + detail) : ("fail: " + detail));
    }

    /** 端到端自检：zxing 现生成一张二维码 Bitmap → ML Kit 解 → 比对文本。 */
    private String selfDecode() {
        Object bmp = null;
        try {
            Class<?> writerCls = Class.forName("com.google.zxing.qrcode.QRCodeWriter");
            Object writer = writerCls.getConstructor().newInstance();
            Class<?> fmtCls = Class.forName("com.google.zxing.BarcodeFormat");
            Object qrFmt = fmtCls.getField("QR_CODE").get(null);
            Object matrix = writerCls
                    .getMethod("encode", String.class, fmtCls, int.class, int.class)
                    .invoke(writer, SELF_TEXT, qrFmt, 240, 240);
            Class<?> matrixCls = Class.forName("com.google.zxing.common.BitMatrix");
            Method get = matrixCls.getMethod("get", int.class, int.class);
            int w = ((Integer) matrixCls.getMethod("getWidth").invoke(matrix)).intValue();
            int h = ((Integer) matrixCls.getMethod("getHeight").invoke(matrix)).intValue();
            int[] px = new int[w * h];
            for (int y = 0; y < h; y++) {
                for (int x = 0; x < w; x++) {
                    boolean on = ((Boolean) get.invoke(matrix, x, y)).booleanValue();
                    px[y * w + x] = on ? 0xFF000000 : 0xFFFFFFFF;
                }
            }
            Class<?> cfgCls = Class.forName("android.graphics.Bitmap$Config");
            Object cfg = cfgCls.getField("ARGB_8888").get(null);
            bmp = bitmapCls.getMethod("createBitmap", int[].class, int.class, int.class, cfgCls)
                    .invoke(null, px, w, h, cfg);
            long t0 = System.currentTimeMillis();
            String text = decodeBitmap(bmp, "self");
            long ms = System.currentTimeMillis() - t0;
            if (SELF_TEXT.equals(text)) {
                return "ok(" + ms + "ms)";
            }
            return "fail(text=" + text + " err=" + lastError + ")";
        } catch (Throwable t) {
            return "fail:" + oneLine(t);
        } finally {
            if (bmp != null && bmpRecycle != null) {
                try {
                    bmpRecycle.invoke(bmp);
                } catch (Throwable ignored) {
                }
            }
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
        return s.length() > 120 ? s.substring(0, 120) : s;
    }

    // ==================== 对外接口：单张图（GIF / 兜底） ====================

    /** 灰度字节（Y 平面，长度 w*h）直接解码。 */
    public String decode(byte[] gray, int w, int h) {
        if (gray == null || w <= 0 || h <= 0 || gray.length < w * h) {
            lastError = "bad buffer len=" + (gray == null ? -1 : gray.length)
                    + " need=" + (w * h);
            return null;
        }
        String t = mlRunGray(gray, w, h);
        if (t != null) {
            lastMode = "ml";
            cntMl++;
            return t;
        }
        if (mlScanner != null) {
            return null;          // ML Kit 可用就以它为准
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

    // ==================== 对外接口：视频（主路径） ====================

    /**
     * 打开视频，建 slots 个 MediaMetadataRetriever（每个 slot 一个，互不干扰）。
     *
     * @return 视频总帧数；失败返回 -1（原因见 getLastError）
     */
    public synchronized int openVideo(String path, int slots) {
        closeVideo();
        int n = Math.max(1, Math.min(slots, MAX_SLOTS));
        try {
            Class<?> cls = Class.forName("android.media.MediaMetadataRetriever");
            mmrSetDataSource = cls.getMethod("setDataSource", String.class);
            mmrExtract = cls.getMethod("extractMetadata", int.class);
            mmrGetAtTime = cls.getMethod("getFrameAtTime", long.class, int.class);
            mmrRelease = cls.getMethod("release");
            try {
                mmrGetAtIndex = cls.getMethod("getFrameAtIndex", int.class);
            } catch (Throwable ignored) {
                mmrGetAtIndex = null;      // API < 28
            }
            initBitmapMethods();
            initMl();

            for (int i = 0; i < n; i++) {
                Object r = cls.getConstructor().newInstance();
                mmrSetDataSource.invoke(r, path);
                mmrs[i] = r;
            }
            mmrOpen = n;

            Object v = mmrExtract.invoke(mmrs[0], 32);   // METADATA_KEY_VIDEO_FRAME_COUNT
            int count = (v == null) ? 0 : Integer.parseInt(v.toString());
            double fps = 30.0;
            try {
                Object fr = mmrExtract.invoke(mmrs[0], 25);   // CAPTURE_FRAMERATE
                Object dur = mmrExtract.invoke(mmrs[0], 9);   // DURATION(ms)
                if (fr != null) {
                    fps = Double.parseDouble(fr.toString());
                } else if (dur != null && count > 0) {
                    fps = count / (Integer.parseInt(dur.toString()) / 1000.0);
                }
            } catch (Throwable ignored) {
            }
            if (fps <= 0) {
                fps = 30.0;
            }
            videoFps = fps;
            videoFrames = count;
            cntFrame = 0;
            return count;
        } catch (Throwable t) {
            lastError = "open: " + oneLine(t);
            closeVideo();
            return -1;
        }
    }

    /**
     * 取第 idx 帧并在 Java 内直接送 ML Kit。
     * slot 只是「用哪个 retriever」，Python 侧按线程分配，避免同一 MMR 并发。
     */
    public String decodeFrame(int slot, int idx) {
        if (mmrOpen <= 0) {
            lastError = "video closed";
            return null;
        }
        int s = slot % mmrOpen;
        if (s < 0) {
            s = 0;
        }
        Object bmp = null;
        synchronized (SLOT_LOCKS[s]) {
            try {
                if (mmrGetAtIndex != null) {
                    bmp = mmrGetAtIndex.invoke(mmrs[s], idx);
                } else {
                    long us = (long) (idx * 1000000.0 / videoFps);
                    bmp = mmrGetAtTime.invoke(mmrs[s], us, 3);   // OPTION_CLOSEST
                }
            } catch (Throwable t) {
                lastError = "frame " + idx + ": " + oneLine(t);
                return null;
            }
        }
        if (bmp == null) {
            lastError = "frame null " + idx;
            return null;
        }
        cntFrame++;
        try {
            return decodeBitmap(bmp, "mlv");
        } finally {
            try {
                if (bmpRecycle != null) {
                    bmpRecycle.invoke(bmp);
                }
            } catch (Throwable ignored) {
            }
        }
    }

    /** 释放所有 retriever（幂等）。 */
    public synchronized void closeVideo() {
        for (int i = 0; i < MAX_SLOTS; i++) {
            if (mmrs[i] != null) {
                try {
                    if (mmrRelease != null) {
                        mmrRelease.invoke(mmrs[i]);
                    }
                } catch (Throwable ignored) {
                }
                mmrs[i] = null;
            }
        }
        mmrOpen = 0;
    }

    // ==================== 内部：Bitmap / ML Kit ====================

    private String decodeBitmap(Object bmp, String mode) {
        initMl();
        lastError = "";
        if (mlScanner == null) {
            lastError = "ml unavailable";
            return null;
        }
        Object small = bmp;
        boolean scaled = false;
        try {
            if (bmpCreateScaled != null && bmpGetWidth != null) {
                int w = ((Integer) bmpGetWidth.invoke(bmp)).intValue();
                int h = ((Integer) bmpGetHeight.invoke(bmp)).intValue();
                int m = Math.max(w, h);
                if (m > 1920) {
                    double r = 1920.0 / m;
                    Object s2 = bmpCreateScaled.invoke(null, bmp,
                            Integer.valueOf((int) (w * r)), Integer.valueOf((int) (h * r)),
                            Boolean.TRUE);
                    if (s2 != null) {
                        small = s2;
                        scaled = true;
                    }
                }
            }
            Object img = mlFromBitmap.invoke(null, small, Integer.valueOf(0));
            Object task = mlProcess.invoke(mlScanner, img);
            Object res = awaitTask(task);
            String t = firstText(res);
            if (t != null) {
                lastMode = mode;
            } else {
                lastError = "notfound";
            }
            return t;
        } catch (Throwable e) {
            lastError = "ml: " + oneLine(e);
            return null;
        } finally {
            if (scaled) {
                try {
                    if (bmpRecycle != null) {
                        bmpRecycle.invoke(small);
                    }
                } catch (Throwable ignored) {
                }
            }
        }
    }

    private String mlRunGray(byte[] gray, int w, int h) {
        initMl();
        if (mlScanner == null || mlFromByteArray == null) {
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
            Object img = mlFromByteArray.invoke(null, nv21, Integer.valueOf(w),
                    Integer.valueOf(h), Integer.valueOf(0), Integer.valueOf(mlFmtNv21));
            Object task = mlProcess.invoke(mlScanner, img);
            Object res = awaitTask(task);
            String t = firstText(res);
            if (t == null && lastError.length() == 0) {
                lastError = "notfound";
            }
            return t;
        } catch (Throwable e) {
            lastError = "ml: " + oneLine(e);
            return null;
        }
    }

    private static Object awaitTask(Object task) throws Throwable {
        if (mlAwaitT != null) {
            return mlAwaitT.invoke(null, task, Long.valueOf(15000L), TimeUnit.MILLISECONDS);
        }
        if (mlAwait != null) {
            return mlAwait.invoke(null, task);
        }
        long deadline = System.currentTimeMillis() + 15000;
        while (!((Boolean) mlIsComplete.invoke(task))) {
            if (System.currentTimeMillis() > deadline) {
                throw new RuntimeException("task timeout");
            }
            Thread.sleep(2);
        }
        return mlGetResult.invoke(task);
    }

    private static String firstText(Object res) {
        if (!(res instanceof List)) {
            return null;
        }
        List<?> list = (List<?>) res;
        for (int i = 0; i < list.size(); i++) {
            Object t = null;
            try {
                if (mlGetRawValue != null) {
                    t = mlGetRawValue.invoke(list.get(i));
                } else if (mlGetDisplayValue != null) {
                    t = mlGetDisplayValue.invoke(list.get(i));
                }
            } catch (Throwable ignored) {
                t = null;
            }
            if (t instanceof String && ((String) t).length() > 0) {
                return (String) t;
            }
        }
        return null;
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
