package local.era.companion;

import java.io.BufferedInputStream;
import java.io.Closeable;
import java.io.DataInputStream;
import java.io.EOFException;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;

/** Sequential AAC-LC reader. A phone reboot may leave the final packet incomplete. */
final class Adts implements Closeable {
    private static final int[] RATES = {96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050,
                                        16000, 12000, 11025, 8000, 7350};
    private final DataInputStream stream;
    private final byte[] header = new byte[7];
    final byte[] frame = new byte[8192];
    int size, rate, packets;
    byte[] config;

    Adts(File input) throws IOException {
        stream = new DataInputStream(new BufferedInputStream(new FileInputStream(input), 65536));
    }

    boolean next() throws IOException {
        try {
            stream.readFully(header);
            int type = ((header[2] >>> 6) & 3) + 1;
            int frequency = (header[2] >>> 2) & 15;
            int channels = ((header[2] & 1) << 2) | ((header[3] >>> 6) & 3);
            int length = ((header[3] & 3) << 11) | ((header[4] & 255) << 3) | ((header[5] >>> 5) & 7);
            int crc = (header[1] & 1) == 0 ? 2 : 0;
            size = length - 7 - crc;
            if ((header[0] & 255) != 255 || (header[1] & 246) != 240 || type != 2 || channels != 1 ||
                frequency >= RATES.length || (header[6] & 3) != 0 || size <= 0 ||
                (rate != 0 && rate != RATES[frequency])) throw new IOException("Invalid AAC frame");
            if (crc != 0) stream.readUnsignedShort();
            stream.readFully(frame, 0, size);
            if (rate == 0) {
                rate = RATES[frequency];
                config = new byte[]{(byte)((type << 3) | (frequency >> 1)), (byte)((frequency << 7) | (channels << 3))};
            }
            packets++;
            return true;
        } catch (EOFException incomplete) {
            return false;
        }
    }

    long timeUs() { return packets * 1024000000L / rate; }
    @Override public void close() throws IOException { stream.close(); }
}
