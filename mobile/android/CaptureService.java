package local.era.companion;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.media.MediaRecorder;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;

/** Explicit user-started capture only. Never restart the microphone on service or device restart. */
public final class CaptureService extends Service {
    static final String CHANNEL = "era.recorder";
    private static final int NOTICE = 304;
    private static final String BEGIN = "begin", END = "stop";
    private final Handler handler = new Handler(Looper.getMainLooper());
    private AudioStore store;
    private MediaRecorder recorder;
    private PowerManager.WakeLock lock;
    private boolean running;

    static void start(Context context, String kind) {
        AudioStore store = AudioStore.get(context);
        if (!store.begin(kind)) return;
        Intent intent = new Intent(context, CaptureService.class).setAction(BEGIN).putExtra("id", store.id);
        try { context.startForegroundService(intent); }
        catch (RuntimeException issue) { store.error("Открой Эру на экране и повтори запись."); }
    }

    static void stop(Context context) {
        AudioStore store = AudioStore.get(context);
        if (!store.recording()) return;
        try { context.startService(stopIntent(context, store.id)); }
        catch (RuntimeException issue) { store.message = "Останови запись через уведомление Эры."; }
    }

    private static Intent stopIntent(Context context, String id) {
        return new Intent(context, CaptureService.class).setAction(END).putExtra("id", id);
    }

    @Override public IBinder onBind(Intent intent) { return null; }

    private Notification notification() {
        NotificationManager manager = getSystemService(NotificationManager.class);
        NotificationChannel channel = new NotificationChannel(CHANNEL, "Запись голоса", NotificationManager.IMPORTANCE_LOW);
        channel.setShowBadge(false);
        manager.createNotificationChannel(channel);
        if (!manager.areNotificationsEnabled() || manager.getNotificationChannel(CHANNEL).getImportance() ==
            NotificationManager.IMPORTANCE_NONE) throw new SecurityException("Notifications disabled");
        int flags = PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE;
        PendingIntent view = PendingIntent.getActivity(this, 0,
            new Intent(this, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP), flags);
        PendingIntent stop = PendingIntent.getService(this, store.id.hashCode(), stopIntent(this, store.id), flags);
        return new Notification.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("lecture".equals(store.kind) ? "Эра · Запись лекции" : "Эра · Диктовка")
            .setContentText("Микрофон включён. Запись идёт на телефоне.")
            .setWhen(System.currentTimeMillis()).setUsesChronometer(true).setOngoing(true)
            .setOnlyAlertOnce(true).setContentIntent(view).setCategory(Notification.CATEGORY_SERVICE)
            .addAction(new Notification.Action.Builder(android.R.drawable.ic_media_pause, "Остановить", stop).build())
            .build();
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        store = AudioStore.get(this);
        if (intent == null || !store.id.equals(intent.getStringExtra("id"))) {
            if (!running) stopSelf(startId);
            return START_NOT_STICKY;
        }
        if (END.equals(intent.getAction())) {
            if (running) finish(true, "");
            else stopSelf(startId);
            return START_NOT_STICKY;
        }
        if (running || !BEGIN.equals(intent.getAction()) || !"preparing".equals(store.state)) {
            if (!running) stopSelf(startId);
            return START_NOT_STICKY;
        }
        try {
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED)
                throw new SecurityException();
            Notification notice = notification();
            if (Build.VERSION.SDK_INT >= 30)
                startForeground(NOTICE, notice, ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE);
            else startForeground(NOTICE, notice);
            int limit = ("lecture".equals(store.kind) ? 180 : 3) * 60 * 1000;
            lock = getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Era:Capture");
            lock.acquire(limit + 30000L);
            recorder = Build.VERSION.SDK_INT >= 31 ? new MediaRecorder(this) : new MediaRecorder();
            recorder.setAudioSource(MediaRecorder.AudioSource.MIC);
            recorder.setOutputFormat(MediaRecorder.OutputFormat.AAC_ADTS);
            recorder.setAudioEncoder(MediaRecorder.AudioEncoder.AAC);
            recorder.setAudioChannels(1);
            recorder.setAudioSamplingRate(32000);
            recorder.setAudioEncodingBitRate(64000);
            recorder.setMaxDuration(limit);
            recorder.setMaxFileSize(store.captureLimit);
            recorder.setOutputFile(store.raw().getAbsolutePath());
            recorder.setOnErrorListener((r, what, extra) -> finish(false, "Запись была прервана."));
            recorder.setOnInfoListener((r, what, extra) -> {
                if (what == MediaRecorder.MEDIA_RECORDER_INFO_MAX_DURATION_REACHED ||
                    what == MediaRecorder.MEDIA_RECORDER_INFO_MAX_FILESIZE_REACHED)
                    finish(false, "Достигнут предел записи.");
            });
            recorder.prepare();
            recorder.start();
            running = true;
            store.started();
            handler.postDelayed(() -> finish(false, "Достигнут предел записи."), limit);
        } catch (Exception failure) {
            release();
            store.raw().delete();
            store.error("Не удалось начать запись. Проверь доступ к микрофону и уведомлениям Эры.");
            stopForeground(STOP_FOREGROUND_REMOVE);
            stopSelf();
        }
        return START_NOT_STICKY;
    }

    private void finish(boolean send, String notice) {
        if (!running) return;
        running = false;
        handler.removeCallbacksAndMessages(null);
        try { recorder.stop(); }
        catch (RuntimeException issue) { notice = "Запись остановилась досрочно."; send = false; }
        finally { release(); }
        store.finish(send, notice);
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf();
    }

    private void release() {
        if (recorder != null) {
            try { recorder.release(); } catch (RuntimeException ignored) {}
            recorder = null;
        }
        if (lock != null && lock.isHeld()) lock.release();
        lock = null;
    }

    @Override public void onDestroy() {
        if (running) finish(false, "Android завершил запись.");
        super.onDestroy();
    }
}
