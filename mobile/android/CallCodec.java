package local.era.companion;

import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.Arrays;
import org.concentus.OpusApplication;
import org.concentus.OpusDecoder;
import org.concentus.OpusEncoder;
import org.concentus.OpusException;

/** The audio worker owns both streams. No device-specific Android codec is required. */
final class CallCodec {
    static final String NAME = "opus1";
    static final int PLAY_RATE = 48000;
    static final int MIC_FRAMES = 1280;
    static final int MAX_BYTES = 1275;
    private static final int PLAY_FRAMES = 1920;
    private final OpusEncoder encoder;
    private final OpusDecoder decoder;
    private final short[] decoded = new short[PLAY_FRAMES];
    private final byte[] payload = new byte[8 + 2 * MAX_BYTES];
    private int captureSeq;
    private boolean started;

    CallCodec() {
        try {
            encoder = new OpusEncoder(16000, 1, OpusApplication.OPUS_APPLICATION_AUDIO);
            encoder.setBitrate(28000);
            encoder.setComplexity(5);
            encoder.setUseVBR(true);
            encoder.setUseConstrainedVBR(true);
            encoder.setUseDTX(false);
            decoder = new OpusDecoder(PLAY_RATE, 1);
        } catch (OpusException unavailable) {
            throw new IllegalStateException("Opus", unavailable);
        }
    }

    void resetMic() { encoder.resetState(); }

    byte[] capture(short[] samples) {
        if (samples.length != MIC_FRAMES) throw new IllegalArgumentException();
        try {
            int length = MIC_FRAMES / 2;
            int first = encoder.encode(samples, 0, length, payload, 8, MAX_BYTES);
            int second = encoder.encode(samples, length, length, payload, 8 + first, MAX_BYTES);
            if (first <= 0 || second <= 0) throw new IllegalStateException();
            ByteBuffer.wrap(payload).order(ByteOrder.LITTLE_ENDIAN)
                .put((byte)'O').put((byte)'1').putShort((short) first).putInt(captureSeq++);
            return Arrays.copyOf(payload, 8 + first + second);
        } catch (OpusException badFrame) {
            throw new IllegalStateException("Opus input", badFrame);
        }
    }

    byte[] playback(int turn, byte[] data) {
        if (data.length <= 12 || data.length > 12 + MAX_BYTES) throw new IllegalArgumentException();
        ByteBuffer header = ByteBuffer.wrap(data).order(ByteOrder.LITTLE_ENDIAN);
        if (header.getInt() != turn || header.get() != 'O' || header.get() != '1')
            throw new IllegalArgumentException();
        int first = header.getShort(), skip = header.getShort(), count = header.getShort();
        if ((first != 0 && first != 1) || (first == 0 && (!started || skip != 0))
                || skip < 0 || count <= 0 || skip + count > PLAY_FRAMES)
            throw new IllegalArgumentException();
        if (first == 1) {
            decoder.resetState();
            started = true;
        }
        try {
            int n = decoder.decode(data, 12, data.length - 12, decoded, 0, PLAY_FRAMES, false);
            if (n != PLAY_FRAMES) throw new IllegalArgumentException();
        } catch (OpusException badFrame) {
            throw new IllegalArgumentException("Opus output", badFrame);
        }
        ByteBuffer bytes = ByteBuffer.allocate(2 * count).order(ByteOrder.LITTLE_ENDIAN);
        bytes.asShortBuffer().put(decoded, skip, count);
        return bytes.array();
    }
}
