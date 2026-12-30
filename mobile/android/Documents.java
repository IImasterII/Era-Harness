package local.era.companion;

import android.content.ClipData;
import android.content.Intent;
import android.net.Uri;
import android.graphics.BitmapFactory;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URL;
import java.net.URLConnection;
import java.nio.channels.Channels;
import java.nio.channels.FileChannel;
import java.nio.charset.StandardCharsets;
import java.nio.file.StandardOpenOption;
import java.util.LinkedHashSet;
import java.util.Locale;
import java.util.UUID;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Only user-selected documents and fixed, authenticated attachment routes. */
final class Documents {
    static final int MAX_ATTACHMENTS = 6;
    private static final String OFFICE = "application/vnd.openxmlformats-officedocument.";
    private static final String DOCX = OFFICE + "wordprocessingml.document";
    private static final String XLSX = OFFICE + "spreadsheetml.sheet";
    private static final String PPTX = OFFICE + "presentationml.presentation";
    private static final Pattern ROUTE = Pattern.compile("/api/(?:"
        + "(?:deliveries|inputs)/[a-f0-9]{32,64}|photos/[a-zA-Z0-9_-]+/original|"
        + "files/job_[a-zA-Z0-9_-]+/[a-f0-9]{24}|audio/[a-f0-9]{32}/(?:original|text|srt))");
    private static final Pattern EXTENDED = Pattern.compile("(?i);\\s*filename\\*\\s*=\\s*UTF-8'[^']*'([^;]+)");
    private static final Pattern PLAIN = Pattern.compile("(?i);\\s*filename\\s*=\\s*(?:\"([^\"]+)\"|([^;]+))");

    static boolean downloadable(Uri uri) {
        String path = uri.getEncodedPath();
        return path != null && uri.getQuery() == null && ROUTE.matcher(path).matches();
    }

    static Intent picker(boolean audio, boolean multiple) {
        Intent open = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE);
        if (audio) return open.setType("audio/*");
        return open.setType("*/*").putExtra(Intent.EXTRA_ALLOW_MULTIPLE, multiple)
            .putExtra(Intent.EXTRA_MIME_TYPES, new String[]{"image/jpeg", "image/png", "image/webp",
                "text/plain", "text/markdown", "text/x-markdown", "text/csv", "application/pdf",
                DOCX, XLSX, PPTX, "application/json", "text/json", "application/octet-stream"});
    }

    static boolean document(Uri uri) {
        return uri != null && "content".equals(uri.getScheme()) &&
            uri.getAuthority() != null && !uri.getAuthority().isEmpty();
    }

    static Uri[] selection(Intent data, int limit) {
        LinkedHashSet<Uri> selected = new LinkedHashSet<>();
        ClipData clip = data.getClipData();
        if (clip != null) {
            if (clip.getItemCount() > limit) throw new IllegalArgumentException();
            for (int i = 0; i < clip.getItemCount(); ++i) selected.add(clip.getItemAt(i).getUri());
        }
        // Some pickers also return the first ClipData entry through getData().
        if (data.getData() != null) selected.add(data.getData());
        if (selected.size() > limit) throw new IllegalArgumentException();
        for (Uri uri : selected) if (!document(uri)) throw new SecurityException();
        return selected.isEmpty() ? null : selected.toArray(new Uri[0]);
    }

    private static String filename(String label, String disposition) {
        if (label == null || label.trim().isEmpty()) {
            Matcher extended = EXTENDED.matcher(disposition), plain = PLAIN.matcher(disposition);
            if (extended.find()) label = Uri.decode(extended.group(1).trim());
            else if (plain.find()) label = plain.group(1) == null ? plain.group(2) : plain.group(1);
            else label = "Файл Эры";
        }
        String name = label.replaceAll("[\\p{Cntrl}\\\\/:*?\"<>|\\u202A-\\u202E\\u2066-\\u2069]", "_")
            .trim().replaceAll("^\\.+|[. ]+$", "");
        if (name.isEmpty()) return "Файл Эры";
        if (name.getBytes(StandardCharsets.UTF_8).length <= 240) return name;
        int dot = name.lastIndexOf('.');
        String suffix = dot > 0 && name.length() - dot <= 16 ? name.substring(dot) : "";
        String base = name.substring(0, Math.min(240, name.length() - suffix.length()));
        while ((base + suffix).getBytes(StandardCharsets.UTF_8).length > 240)
            base = base.substring(0, base.offsetByCodePoints(base.length(), -1));
        return base + suffix;
    }

    private static String mime(String name, String header) {
        switch (name.substring(name.lastIndexOf('.') + 1).toLowerCase(Locale.ROOT)) {
            case "docx": return DOCX;
            case "xlsx": return XLSX;
            case "pptx": return PPTX;
            case "pdf": return "application/pdf";
            case "md": return "text/markdown";
            case "txt": return "text/plain";
            case "csv": return "text/csv";
            case "json": return "application/json";
            case "htm": case "html": return "application/octet-stream";
            case "srt": return "application/x-subrip";
            case "m4a": return "audio/mp4";
            case "flac": return "audio/flac";
            case "ogg": return "audio/ogg";
            case "webp": return "image/webp";
        }
        String type = header == null ? "" : header.split(";", 2)[0].trim();
        if (type.matches("[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+") && !type.equals("application/octet-stream"))
            return type;
        String guess = URLConnection.guessContentTypeFromName(name);
        return guess != null ? guess : "application/octet-stream";
    }

    /** Finish the single network transfer before opening Save As. The private
     * temporary file disappears when the user cancels or the process exits. */
    static final class Download implements AutoCloseable {
        private final FileChannel temporary;
        final String name, type;

        private Download(FileChannel channel, String name, String type) {
            temporary = channel;
            this.name = name;
            this.type = type;
        }

        static Download fetch(File cache, String url, String cookie, String label) throws IOException {
            return fetch(cache, url, cookie, label, 0L);
        }

        static Download fetch(File cache, String url, String cookie, String label, long automatic) throws IOException {
            long limit = Math.min(cache.getUsableSpace(), automatic > 0 ? Gallery.AUTO_LIMIT : Long.MAX_VALUE);
            File path = new File(cache, "era-" + UUID.randomUUID() + ".part");
            FileChannel file = FileChannel.open(path.toPath(), StandardOpenOption.CREATE_NEW,
                StandardOpenOption.READ, StandardOpenOption.WRITE, StandardOpenOption.DELETE_ON_CLOSE);
            try {
                Transfer received = Transfer.receive(file, new URL(url), cookie, limit, automatic);
                String name = filename(label, received.disposition);
                return new Download(file, name, mime(name, received.type));
            } catch (IOException | RuntimeException ex) {
                file.close();
                throw ex;
            }
        }

        private static void copy(InputStream in, OutputStream out, long length) throws IOException {
            byte[] bytes = new byte[65536];
            for (int n; (n = in.read(bytes)) != -1;) {
                if (n > length) throw new IOException();
                out.write(bytes, 0, n);
                length -= n;
            }
            if (length != 0) throw new IOException();
        }

        String imageType() throws IOException {
            BitmapFactory.Options info = new BitmapFactory.Options();
            info.inJustDecodeBounds = true;
            temporary.position(0);
            BitmapFactory.decodeStream(Channels.newInputStream(temporary), null, info);
            temporary.position(0);
            if (info.outWidth <= 0 || info.outHeight <= 0 ||
                    (long)info.outWidth * info.outHeight > 150000000L || info.outMimeType == null) return null;
            String ext = name.substring(name.lastIndexOf('.') + 1).toLowerCase(Locale.ROOT);
            switch (ext) {
                case "jpg": case "jpeg": return "image/jpeg".equals(info.outMimeType) ? info.outMimeType : null;
                case "png": case "webp": case "gif": case "bmp": case "avif": case "heif": case "heic":
                    if (ext.startsWith("hei") && info.outMimeType.startsWith("image/hei"))
                        return info.outMimeType;
                    return ("image/" + ext).equals(info.outMimeType) ? info.outMimeType : null;
                default: return null;
            }
        }

        void save(OutputStream output) throws IOException {
            temporary.position(0);
            if (output == null) throw new IOException();
            copy(Channels.newInputStream(temporary), output, temporary.size());
        }

        @Override public void close() {
            try { temporary.close(); } catch (IOException ignored) {}
        }
    }
}
