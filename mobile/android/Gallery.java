package local.era.companion;

import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.content.SharedPreferences;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.provider.MediaStore;
import java.io.IOException;
import java.io.OutputStream;

/** Publish a new verified image, never read, replace or enumerate the user's library. */
final class Gallery {
    static final long AUTO_LIMIT = 32L * 1024 * 1024;
    private final SharedPreferences prefs;

    Gallery(Context context) {
        prefs = context.getSharedPreferences("gallery", Context.MODE_PRIVATE);
    }

    static boolean supported() { return Build.VERSION.SDK_INT >= 29; }
    long since() { return supported() ? prefs.getLong("since", 0L) : 0L; }
    void enable(boolean value) {
        prefs.edit().putLong("since", value ? System.currentTimeMillis() : 0L).apply();
    }

    synchronized boolean saved(String id) {
        return !id.isEmpty() && prefs.getString("saved", "").contains("|" + id + "|");
    }

    private synchronized void remember(String id) {
        if (id.isEmpty() || saved(id)) return;
        String ids = "|" + id + prefs.getString("saved", "|");
        if (ids.length() > 33 * 512 + 1) ids = ids.substring(0, 33 * 512 + 1);
        prefs.edit().putString("saved", ids).apply();
    }

    void publish(ContentResolver resolver, Documents.Download download, String id, long automatic)
            throws IOException {
        if (!supported() || (automatic > 0 && (since() != automatic || saved(id)))) throw new IOException();
        String type = download.imageType();
        if (type == null) throw new IOException();
        ContentValues values = new ContentValues();
        values.put(MediaStore.MediaColumns.DISPLAY_NAME, download.name);
        values.put(MediaStore.MediaColumns.MIME_TYPE, type);
        values.put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_PICTURES + "/Эра");
        values.put(MediaStore.MediaColumns.IS_PENDING, 1);
        Uri collection = MediaStore.Images.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY);
        Uri created = resolver.insert(collection, values);
        if (created == null) throw new IOException();
        boolean published = false;
        try {
            try (OutputStream dest = resolver.openOutputStream(created, "w")) {
                download.save(dest);
            }
            if (automatic > 0 && since() != automatic) throw new IOException();
            values.clear();
            values.put(MediaStore.MediaColumns.IS_PENDING, 0);
            if (resolver.update(created, values, null, null) != 1) throw new IOException();
            published = true;
            remember(id);
        } finally {
            // Only our own unpublished row from this operation can be rolled back.
            if (!published) {
                try { resolver.delete(created, null, null); } catch (RuntimeException ignored) {}
            }
        }
    }
}
