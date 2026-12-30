package local.era.companion;

import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URL;
import java.nio.channels.Channels;
import java.nio.channels.FileChannel;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLException;

/** One in-process transfer. Never combine bytes without the same strong validator. */
final class Transfer {
    final String disposition, type;
    private final String tag;
    private final long size;

    private Transfer(HttpsURLConnection conn, long limit) throws IOException {
        size = conn.getContentLengthLong();
        disposition = conn.getHeaderField("Content-Disposition");
        type = conn.getContentType();
        tag = conn.getHeaderField("ETag");
        if (size <= 0 || size > limit || disposition == null ||
                !"attachment".equalsIgnoreCase(disposition.split(";", 2)[0].trim())) throw new IOException();
    }

    private boolean resumable() {
        return tag != null && tag.matches("\"sha256-[0-9a-f]{64}\"");
    }

    private boolean same(HttpsURLConnection conn, long offset) {
        return tag.equals(conn.getHeaderField("ETag"))
            && disposition.equals(conn.getHeaderField("Content-Disposition"))
            && conn.getContentLengthLong() == size - offset
            && ("bytes " + offset + "-" + (size - 1) + "/" + size).equals(conn.getHeaderField("Content-Range"));
    }

    static Transfer receive(FileChannel file, URL url, String cookie, long limit, long automatic)
            throws IOException {
        if (!"https".equals(url.getProtocol()) || file.size() != 0) throw new IOException();
        final MessageDigest digest;
        try { digest = MessageDigest.getInstance("SHA-256"); }
        catch (NoSuchAlgorithmException missing) { throw new IOException(missing); }
        byte[] block = new byte[65536];
        OutputStream output = Channels.newOutputStream(file);
        Transfer expected = null;
        for (int attempt = 0; attempt < 3; attempt++) {
            long offset = file.position();
            HttpsURLConnection conn = (HttpsURLConnection) url.openConnection();
            try {
                conn.setInstanceFollowRedirects(false);
                conn.setConnectTimeout(8000);
                conn.setReadTimeout(60000);
                conn.setUseCaches(false);
                conn.setRequestProperty("Cookie", cookie);
                conn.setRequestProperty("Accept-Encoding", "identity");
                if (automatic > 0) conn.setRequestProperty("X-Era-Gallery", Long.toString(automatic));
                if (expected != null) {
                    conn.setRequestProperty("Range", "bytes=" + offset + "-");
                    conn.setRequestProperty("If-Range", expected.tag);
                }
                int status = conn.getResponseCode();
                if (status == 401 || status == 403) throw new SecurityException();
                if (expected == null) {
                    if (status != 200) throw new IOException();
                    expected = new Transfer(conn, limit);
                } else if (status != 206 || !expected.same(conn, offset)) {
                    throw new IOException("File changed while resuming");
                }
                try (InputStream input = conn.getInputStream()) {
                    long left = expected.size - offset;
                    while (left > 0) {
                        int n = input.read(block);
                        if (n < 0) throw new EOFException();
                        if (n == 0 || n > left) throw new IOException();
                        output.write(block, 0, n);
                        digest.update(block, 0, n);
                        left -= n;
                    }
                } catch (SSLException invalid) {
                    throw invalid;
                } catch (IOException interrupted) {
                    if (!expected.resumable() || attempt == 2 || file.position() >= expected.size ||
                            Thread.currentThread().isInterrupted()) throw interrupted;
                    continue;
                }
                if (file.size() != expected.size) throw new IOException();
                if (expected.resumable()) {
                    StringBuilder actual = new StringBuilder();
                    for (byte b : digest.digest()) {
                        actual.append(Character.forDigit((b & 255) >>> 4, 16));
                        actual.append(Character.forDigit(b & 15, 16));
                    }
                    if (!expected.tag.equals("\"sha256-" + actual + "\""))
                        throw new IOException("File integrity check failed");
                }
                file.position(0);
                return expected;
            } finally { conn.disconnect(); }
        }
        throw new IOException();
    }
}
