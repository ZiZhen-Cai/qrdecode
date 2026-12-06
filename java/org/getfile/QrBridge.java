package org.getfile;

import com.google.zxing.BinaryBitmap;
import com.google.zxing.DecodeHintType;
import com.google.zxing.LuminanceSource;
import com.google.zxing.PlanarYUVLuminanceSource;
import com.google.zxing.Result;
import com.google.zxing.common.HybridBinarizer;
import com.google.zxing.qrcode.QRCodeReader;

import java.io.File;
import java.io.FileInputStream;
import java.util.EnumMap;
import java.util.Map;

/**
 * ZXing 解码桥。
 *
 * Android 上 pyjnius 的 FindClass 用的是线程默认类加载器，看不到 app dex 里的类，
 * 直接 autoclass("com.google.zxing...") 会 ClassNotFoundException。
 * 这里把 zxing 的类解析全部放在 Java 内完成，Python 只调用本类。
 */
public class QrBridge {
    private final QRCodeReader reader = new QRCodeReader();
    private final Map<DecodeHintType, Object> hints;
    private volatile String lastError = "";

    public QrBridge() {
        hints = new EnumMap<DecodeHintType, Object>(DecodeHintType.class);
        hints.put(DecodeHintType.TRY_HARDER, Boolean.TRUE);
        hints.put(DecodeHintType.ALSO_INVERTED, Boolean.TRUE);
    }

    public String getLastError() {
        return lastError;
    }

    /** 灰度字节（Y 平面，长度 w*h）直接解码，返回文本或 null。 */
    public String decode(byte[] gray, int w, int h) {
        if (gray == null || w <= 0 || h <= 0 || gray.length < w * h) {
            lastError = "bad buffer";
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
            LuminanceSource src = new PlanarYUVLuminanceSource(gray, w, h, 0, 0, w, h, false);
            BinaryBitmap bmp = new BinaryBitmap(new HybridBinarizer(src));
            Result r = reader.decode(bmp, hints);
            return r == null ? null : r.getText();
        } catch (com.google.zxing.NotFoundException e) {
            lastError = "notfound";
            return null;
        } catch (Exception e) {
            String msg = e.getMessage();
            lastError = e.getClass().getSimpleName() + (msg == null ? "" : ": " + msg);
            return null;
        }
    }
}
