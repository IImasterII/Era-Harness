package local.era.companion;

import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioRecord;
import android.media.AudioRecordingConfiguration;
import android.media.AudioTrack;
import android.media.MediaRecorder;
import android.media.audiofx.AcousticEchoCanceler;
import android.media.audiofx.AudioEffect;
import android.os.Build;
import android.os.Process;
import android.os.SystemClock;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.concurrent.ArrayBlockingQueue;
import okio.ByteString;

/** A single worker owns both native devices. Neither side blocks the other. */
final class ConversationAudio extends Thread {
    interface Listener {
        void captured(ByteString pcm, float level, int db, int epoch);
        void playing(int turn, int epoch);
        void drained(int turn, int epoch);
        void released(String problem);
    }

    static final int RATE = 16000, FRAMES = RATE * 80 / 1000;
    private static final int ENCODING = AudioFormat.ENCODING_PCM_16BIT;
    private final AudioManager manager;
    private final Listener listener;
    private final AudioAttributes attributes;
    private final ArrayBlockingQueue<Chunk> queue = new ArrayBlockingQueue<>(80);
    private volatile boolean running = true, muted;
    volatile int inputEpoch, outputEpoch;
    volatile String micSource = "";
    volatile boolean echoEnabled;
    volatile int zeroMs, recoveries;
    private AudioRecord mic;
    private AudioEffect echo;
    private boolean useMic, skipEcho;
    private long checkedAt;
    private AudioTrack track;
    private int playbackTurn;
    private final short[] samples = new short[FRAMES];
    private int captured, recordingEpoch, playingEpoch;
    private long recordedAt, playedAt, written, lastHead;
    private Chunk current;

    static final class Chunk {
        final int turn, rate, epoch;
        final byte[] raw;
        int offset = 8;
        boolean padded;

        Chunk(int turn, int epoch, ByteString message) {
            this.turn = turn;
            this.epoch = epoch;
            if (message == null) {
                rate = 0;
                raw = null;
                return;
            }
            int size = message.size();
            if (size <= 8 || size > 64008 || size % 2 != 0) throw new IllegalArgumentException();
            raw = message.toByteArray();
            ByteBuffer head = ByteBuffer.wrap(raw).order(ByteOrder.LITTLE_ENDIAN);
            if (head.getInt() != turn) throw new IllegalArgumentException();
            rate = head.getInt();
            if (rate < 8000 || rate > 96000) throw new IllegalArgumentException();
        }
    }

    ConversationAudio(AudioManager manager, AudioAttributes attributes, Listener listener) {
        super("Era call audio");
        this.manager = manager;
        this.attributes = attributes;
        this.listener = listener;
    }

    void mute(boolean value) {
        muted = value;
        inputEpoch++;
    }

    void flushOutput() {
        outputEpoch++;
        queue.clear();
    }

    void enqueue(int turn, ByteString message) {
        if (message != null && message.size() >= 8) {
            int serial = (message.getByte(0) & 255) | (message.getByte(1) & 255) << 8
                    | (message.getByte(2) & 255) << 16 | message.getByte(3) << 24;
            if (serial >= 0 && serial < turn) return;
        }
        if (!queue.offer(new Chunk(turn, outputEpoch, message))) throw new IllegalStateException();
    }

    void shutdown() {
        running = false;
        flushOutput();
        interrupt();
    }

    private static AudioFormat format(int rate, int channel) {
        return new AudioFormat.Builder().setSampleRate(rate).setEncoding(ENCODING)
            .setChannelMask(channel).build();
    }

    private void configureEcho() {
        // Keep the media output path. AEC is optional and local to this input session.
        try {
            if (skipEcho || !AcousticEchoCanceler.isAvailable()) return;
            echo = AcousticEchoCanceler.create(mic.getAudioSessionId());
            if (echo != null) {
                if (!echo.getEnabled()) echo.setEnabled(true);
                echoEnabled = echo.getEnabled();
            }
        } catch (RuntimeException unsupported) {
            echoEnabled = false;
        }
    }

    private void checkMicAccess() {
        if (manager.isMicrophoneMute()) throw new SecurityException();
        if (Build.VERSION.SDK_INT >= 29 && mic != null) {
            AudioRecordingConfiguration config = mic.getActiveRecordingConfiguration();
            if (config != null && config.isClientSilenced()) throw new SecurityException();
        }
        checkedAt = SystemClock.elapsedRealtime();
    }

    private void openMic() {
        checkMicAccess();
        int min = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, ENCODING);
        if (min <= 0) throw new IllegalStateException();
        AudioRecord.Builder builder = new AudioRecord.Builder()
            .setAudioSource(useMic ? MediaRecorder.AudioSource.MIC : MediaRecorder.AudioSource.VOICE_RECOGNITION)
            .setAudioFormat(format(RATE, AudioFormat.CHANNEL_IN_MONO))
            .setBufferSizeInBytes(Math.max(min * 2, FRAMES * 4));
        if (Build.VERSION.SDK_INT >= 30) builder.setPrivacySensitive(true);
        mic = builder.build();
        if (mic.getState() != AudioRecord.STATE_INITIALIZED) throw new IllegalStateException();
        configureEcho();
        mic.startRecording();
        if (mic.getRecordingState() != AudioRecord.RECORDSTATE_RECORDING) throw new IllegalStateException();
        micSource = useMic ? "MIC" : "VOICE_RECOGNITION";
        recordedAt = SystemClock.elapsedRealtime();
    }

    private void recoverMic() {
        // Never switch inputs when Android silences us or another app owns the microphone.
        checkMicAccess();
        if (useMic) throw new IllegalStateException();
        if (skipEcho || !echoEnabled) useMic = true;
        skipEcho = true;
        recoveries++;
        stopMic();
    }

    private void stopMic() {
        captured = zeroMs = 0;
        echoEnabled = false;
        if (mic == null) return;
        try { mic.stop(); } catch (RuntimeException ignored) {}
        try { if (echo != null) echo.release(); } catch (RuntimeException ignored) {}
        try { mic.release(); } catch (RuntimeException ignored) {}
        mic = null;
        echo = null;
    }

    static float encode(short[] data, byte[] pcm) {
        return (float)Math.min(1, 5 * encodeRms(data, pcm));
    }

    private static double encodeRms(short[] data, byte[] pcm) {
        long energy = 0;
        for (int i = 0; i < data.length; ++i) {
            int sample = data[i];
            energy += sample * sample;
            pcm[2 * i] = (byte)sample;
            pcm[2 * i + 1] = (byte)(sample >> 8);
        }
        return Math.sqrt((double)energy / data.length) / 32768;
    }

    private void capture() {
        int epoch = inputEpoch;
        if (epoch != recordingEpoch || (muted && mic != null)) {
            stopMic();
            recordingEpoch = epoch;
        }
        if (muted || !running) return;
        if (mic == null) {
            try {
                openMic();
            } catch (UnsupportedOperationException | IllegalArgumentException | IllegalStateException failed) {
                recoverMic();
                return;
            }
        }
        if (mic.getRecordingState() != AudioRecord.RECORDSTATE_RECORDING) {
            recoverMic();
            return;
        }
        int n = mic.read(samples, captured, FRAMES - captured, AudioRecord.READ_NON_BLOCKING);
        long now = SystemClock.elapsedRealtime();
        if (now - checkedAt >= 500) checkMicAccess();
        if (n < 0 || now - recordedAt > 4000) {
            recoverMic();
            return;
        }
        if (n > 0) recordedAt = now;
        captured += n;
        if (captured == FRAMES) {
            captured = 0;
            byte[] pcm = new byte[FRAMES * 2];
            double rms = encodeRms(samples, pcm);
            float level = (float)Math.min(1, 5 * rms);
            int db = rms == 0 ? -120 : Math.max(-120, (int)Math.round(20 * Math.log10(rms)));
            // Quiet speech still has nonzero PCM. Ignore zeros from AEC during playback.
            zeroMs = rms == 0 && track == null ? zeroMs + FRAMES * 1000 / RATE : 0;
            if (zeroMs >= 3200 && !useMic) {
                recoverMic();
                return;
            }
            if (running && !muted && inputEpoch == epoch)
                listener.captured(ByteString.of(pcm), level, db, epoch);
        }
    }

    static int playbackBufferBytes(int rate, int minBytes) {
        // Round 125 ms to whole mono PCM16 frames before converting to bytes.
        // At 44.1 kHz, rate / 4 would be 11025 bytes, which AudioTrack rejects.
        int frames = (rate + 7) / 8;
        return Math.max(minBytes * 2, frames * Short.BYTES);
    }

    private void startTrack(int rate) {
        int min = AudioTrack.getMinBufferSize(rate, AudioFormat.CHANNEL_OUT_MONO, ENCODING);
        if (min <= 0) throw new IllegalStateException();
        track = new AudioTrack.Builder().setAudioAttributes(attributes)
            .setAudioFormat(format(rate, AudioFormat.CHANNEL_OUT_MONO))
            .setTransferMode(AudioTrack.MODE_STREAM)
            .setBufferSizeInBytes(playbackBufferBytes(rate, min)).build();
        if (track.getState() != AudioTrack.STATE_INITIALIZED) throw new IllegalStateException();
        if (Build.VERSION.SDK_INT >= 31) {
            try {
                track.setStartThresholdInFrames(Math.min(rate / 16, track.getBufferSizeInFrames()));
            } catch (UnsupportedOperationException | IllegalStateException | IllegalArgumentException unsupported) {
                // Device mixer uses its default threshold. Final padding covers short phrases.
            }
        }
        track.play();
        playedAt = SystemClock.elapsedRealtime();
    }

    private void stopTrack() {
        current = null;
        written = lastHead = 0;
        if (track == null) return;
        try { track.pause(); track.flush(); } catch (RuntimeException ignored) {}
        try { track.release(); } catch (RuntimeException ignored) {}
        track = null;
    }

    private void play() {
        int epoch = outputEpoch;
        if (playingEpoch != epoch) {
            Chunk fresh = current != null && current.epoch == epoch ? current : null;
            stopTrack();
            current = fresh;
            playingEpoch = epoch;
        }
        if (current == null) {
            current = queue.poll();
            if (current != null && lastHead >= written) playedAt = SystemClock.elapsedRealtime();
        }
        if (current == null) return;
        if (current.epoch != epoch) {
            if (current.epoch != outputEpoch) current = null;
            return;
        }
        if (current.raw != null) {
            if (track == null) {
                startTrack(current.rate);
                playbackTurn = current.turn;
            }
            if (current.rate != track.getSampleRate()) throw new IllegalStateException();
            int n = track.write(current.raw, current.offset, current.raw.length - current.offset,
                                AudioTrack.WRITE_NON_BLOCKING);
            if (n < 0 || n % 2 != 0) throw new IllegalStateException();
            current.offset += n;
            written += n / 2;
            if (current.offset == current.raw.length) current = null;
        } else if (track == null || written == 0) {
            throw new IllegalStateException();
        } else if (!current.padded) {
            // A short final packet may be smaller than the device's startup threshold.
            // Silence primes a stopped mixer but does not count towards the actual answer.
            short[] pad = new short[Math.min(track.getBufferSizeInFrames(), track.getSampleRate())];
            if (track.write(pad, 0, pad.length, AudioTrack.WRITE_NON_BLOCKING) < 0)
                throw new IllegalStateException();
            current.padded = true;
        }
        long head = Integer.toUnsignedLong(track.getPlaybackHeadPosition());
        long now = SystemClock.elapsedRealtime();
        if (head != lastHead) {
            if (lastHead == 0 && running && epoch == outputEpoch)
                listener.playing(playbackTurn, epoch);
            lastHead = head;
            playedAt = now;
        }
        if (current != null && current.raw == null && head >= written) {
            int turn = current.turn;
            stopTrack();
            if (running && epoch == outputEpoch) listener.drained(turn, epoch);
        } else if ((written > head || current != null) && now - playedAt > 5000) {
            throw new IllegalStateException();
        }
    }

    @Override public void run() {
        String problem = "";
        boolean output = false;
        try {
            Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO);
            while (running) {
                output = false;
                capture();
                output = true;
                if (running) play();
                Thread.sleep(muted && track == null && queue.isEmpty() ? 60 : 8);
            }
        } catch (InterruptedException stopped) {
            Thread.currentThread().interrupt();
        } catch (RuntimeException failure) {
            if (output) {
                if (written == 0 && current != null && current.rate > 0)
                    problem = "Не удалось запустить звук ответа (" + current.rate + " Гц). Текст есть в диалоге.";
                else problem = "Прервалось воспроизведение ответа. Текст есть в диалоге.";
            } else if (failure instanceof SecurityException) {
                problem = "Android заглушил микрофон. Проверь доступ к нему и закрой другие приложения с записью.";
            } else {
                problem = "Прервалась запись с микрофона. Закрой другие приложения с записью и повтори.";
            }
        } finally {
            stopMic();
            stopTrack();
            queue.clear();
            listener.released(problem);
        }
    }
}
