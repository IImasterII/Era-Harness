package local.era.companion;

import android.content.Context;
import android.media.MediaCodec;
import android.media.MediaFormat;
import android.media.MediaMetadataRetriever;
import android.media.MediaMuxer;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URL;
import java.nio.ByteBuffer;
import java.util.UUID;
import java.util.regex.Pattern;
import javax.net.ssl.HttpsURLConnection;
import org.json.JSONObject;

/** One pending private recording, shared by the activity and the non-exported service.
 * State transitions happen on the main thread. Disk and network work runs separately. */
final class AudioStore {
    private static AudioStore shared;
    private static final Pattern SAVED = Pattern.compile("(lecture|dictate)-[0-9a-f]{32}\\.(aac|m4a)");
    private final Context app;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final File folder;
    String state = "idle", kind = "", id = "", message = "";
    private long began, seconds;
    long captureLimit;
    boolean autoSend;
    private boolean acknowledged;

    static AudioStore get(Context context) {
        if (shared == null) shared = new AudioStore(context.getApplicationContext());
        return shared;
    }

    private AudioStore(Context context) {
        app = context;
        folder = new File(app.getNoBackupFilesDir(), "voice");
        if (!folder.isDirectory() && !folder.mkdir()) {
            error("На телефоне нет места для записи.");
            return;
        }
        File[] files = folder.listFiles();
        if (files == null) return;
        for (File file : files) {
            if (!SAVED.matcher(file.getName()).matches()) continue;
            String name = file.getName();
            kind = name.substring(0, name.indexOf('-'));
            id = name.substring(kind.length() + 1, name.indexOf('.'));
            if (output().isFile()) {
                raw().delete();
                state = "preparing";
                File clip = output();
                new Thread(() -> {
                    MediaMetadataRetriever meta = new MediaMetadataRetriever();
                    long duration = 0;
                    try {
                        meta.setDataSource(clip.getAbsolutePath());
                        duration = Long.parseLong(meta.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION));
                    } catch (Exception ignored) {
                        // A missing duration does not invalidate a recoverable recording.
                    } finally {
                        try { meta.release(); } catch (Exception ignored) {}
                    }
                    long ms = duration;
                    main.post(() -> saved(ms / 1000, "Запись осталась на телефоне."));
                }, "era-duration").start();
            } else {
                finish(false, "После прерывания восстановлена доступная часть записи.");
            }
            break;
        }
    }

    File raw() { return new File(folder, kind + "-" + id + ".aac"); }
    File output() { return new File(folder, kind + "-" + id + ".m4a"); }
    File current() { return output().isFile() ? output() : raw(); }
    boolean free() { return "idle".equals(state) || "error".equals(state) || "uploaded".equals(state); }
    boolean saved() { return "saved".equals(state); }
    boolean recording() { return "recording".equals(state); }
    long elapsed() { return recording() ? (SystemClock.elapsedRealtime() - began) / 1000 : seconds; }

    void reported() {
        if (!"uploaded".equals(state) || acknowledged) return;
        acknowledged = true;
        String sent = id;
        main.postDelayed(() -> {
            if ("uploaded".equals(state) && sent.equals(id)) {
                state = "idle";
                seconds = 0;
                id = kind = message = "";
            }
        }, 10000);
    }

    String json() {
        try {
            return new JSONObject().put("state", state).put("kind", kind).put("id", id)
                .put("message", message).put("seconds", elapsed()).put("canUpload", saved() && output().isFile()).toString();
        } catch (Exception ignored) { return "{\"state\":\"error\"}"; }
    }

    void error(String why) {
        if (!free() && !"preparing".equals(state)) { message = why; return; }
        state = "error";
        message = why;
        autoSend = false;
    }

    boolean begin(String mode) {
        if (!free() || !("lecture".equals(mode) || "dictate".equals(mode))) return false;
        // Allow a shorter lecture when only part of the full three-hour budget fits.
        captureLimit = Math.min(94000000L, (folder.getUsableSpace() - 8L * 1024 * 1024) / 2);
        if (captureLimit < 2L * 1024 * 1024) {
            error("Освободи место на телефоне для записи.");
            return false;
        }
        id = UUID.randomUUID().toString().replace("-", "");
        kind = mode;
        state = "preparing";
        message = "";
        seconds = 0;
        autoSend = false;
        return true;
    }

    void started() {
        began = SystemClock.elapsedRealtime();
        state = "recording";
    }

    private void saved(long length, String msg) {
        seconds = length;
        state = "saved";
        message = msg;
    }

    /** Capture to ADTS before packaging into M4A. All complete packets survive an interrupted stop. */
    void finish(boolean send, String why) {
        seconds = elapsed();
        state = "preparing";
        File source = raw(), dest = output(), tmp = new File(folder, "pack.part");
        if (source.length() < 8) {
            source.delete();
            error("Запись слишком короткая или микрофон недоступен.");
            return;
        }
        new Thread(() -> {
            try {
                long duration = packageAudio(source, tmp);
                if (!tmp.renameTo(dest)) throw new IOException();
                source.delete();
                main.post(() -> {
                    autoSend = send && "dictate".equals(kind);
                    saved(duration, why);
                });
            } catch (Exception issue) {
                tmp.delete();
                main.post(() -> saved(seconds, "Не удалось собрать M4A. Сохрани исходную запись AAC на телефоне."));
            }
        }, "era-package-aac").start();
    }

    private static long packageAudio(File source, File target) throws IOException {
        try (Adts packets = new Adts(source)) {
            if (!packets.next()) throw new IOException("Empty recording");
            MediaFormat format = MediaFormat.createAudioFormat("audio/mp4a-latm", packets.rate, 1);
            format.setByteBuffer("csd-0", ByteBuffer.wrap(packets.config));
            MediaMuxer mux = new MediaMuxer(target.getAbsolutePath(), MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4);
            try {
                int track = mux.addTrack(format);
                mux.start();
                ByteBuffer bytes = ByteBuffer.allocateDirect(packets.frame.length);
                MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
                long time = 0;
                do {
                    bytes.clear();
                    bytes.put(packets.frame, 0, packets.size);
                    bytes.flip();
                    info.set(0, packets.size, time, MediaCodec.BUFFER_FLAG_KEY_FRAME);
                    mux.writeSampleData(track, bytes, info);
                    time = packets.timeUs();
                } while (packets.next());
                mux.stop();
                return time / 1000000;
            } finally { mux.release(); }
        }
    }

    void discard() {
        if (!saved()) return;
        File clip = current();
        if (!clip.delete() || (raw().exists() && !raw().delete())) {
            message = "Не удалось удалить запись с телефона.";
            return;
        }
        state = "idle";
        autoSend = false;
        seconds = 0;
        id = kind = message = "";
    }

    private static void copy(File source, OutputStream out) throws IOException {
        try (InputStream in = new FileInputStream(source)) {
            byte[] buffer = new byte[65536];
            for (int n; (n = in.read(buffer)) >= 0;) out.write(buffer, 0, n);
        }
    }

    void export(Uri target, String expectedId) {
        if (!saved() || !id.equals(expectedId)) return;
        File source = current();
        state = "preparing";
        autoSend = false;
        new Thread(() -> {
            try {
                try (OutputStream out = app.getContentResolver().openOutputStream(target)) { copy(source, out); }
                main.post(() -> saved(seconds, "Копия сохранена на телефоне."));
            } catch (Exception error) {
                main.post(() -> saved(seconds, "Не удалось сохранить копию. Исходник остался в Эре."));
            }
        }, "era-save-audio").start();
    }

    void upload(String origin, String cookie) {
        if (!saved()) return;
        autoSend = false;
        if (!output().isFile()) {
            message = "Доступно сохранение исходного AAC. Загрузка требует M4A.";
            return;
        }
        if (cookie == null || cookie.isEmpty()) {
            message = "Подключи телефон к ПК. Запись сохранена в Эре.";
            return;
        }
        File source = output();
        String requestId = id;
        String endpoint = origin + "/api/audio/upload/" + kind + "/" + requestId;
        state = "uploading";
        message = "";
        new Thread(() -> {
            HttpsURLConnection conn = null;
            try {
                conn = (HttpsURLConnection)new URL(endpoint).openConnection();
                conn.setRequestMethod("POST");
                conn.setInstanceFollowRedirects(false);
                conn.setConnectTimeout(8000);
                conn.setReadTimeout(90000);
                conn.setUseCaches(false);
                conn.setRequestProperty("Cookie", cookie);
                conn.setRequestProperty("Origin", origin);
                conn.setRequestProperty("X-Era", "mobile");
                conn.setRequestProperty("Content-Type", "audio/mp4");
                conn.setFixedLengthStreamingMode(source.length());
                conn.setDoOutput(true);
                try (OutputStream stream = conn.getOutputStream()) { copy(source, stream); }
                int status = conn.getResponseCode();
                if (status < 200 || status >= 300) {
                    String reason = status == 401 ? "Подключи телефон заново." :
                        status == 403 || status == 409 ? "Проверь разрешения и режим работы на ПК." :
                        status == 413 ? "Размер записи превышает ограничение сервера." : "ПК не принял запись.";
                    main.post(() -> saved(seconds, reason + " Запись остаётся на телефоне."));
                    return;
                }
                ByteArrayOutputStream result = new ByteArrayOutputStream();
                try (InputStream in = conn.getInputStream()) {
                    byte[] block = new byte[4096];
                    for (int n; (n = in.read(block)) >= 0;) {
                        if (result.size() + n > 65536) throw new IOException();
                        result.write(block, 0, n);
                    }
                }
                if (!requestId.equals(new JSONObject(result.toString("UTF-8")).optString("id"))) throw new IOException();
                main.post(() -> {
                    if (!source.delete()) {
                        saved(seconds, "Запись получена ПК. Удали локальную копию вручную.");
                        return;
                    }
                    state = "uploaded";
                    acknowledged = false;
                    message = "Запись передана на ПК.";
                });
            } catch (Exception error) {
                main.post(() -> saved(seconds, "Проверь Wi-Fi. Запись остаётся на телефоне, можно повторить отправку."));
            } finally {
                if (conn != null) conn.disconnect();
            }
        }, "era-upload-audio").start();
    }
}
