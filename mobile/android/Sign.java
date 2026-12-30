import com.android.apksig.ApkSigner;
import com.android.apksig.ApkVerifier;
import java.io.*;
import java.security.*;
import java.security.cert.X509Certificate;
import java.util.List;

/** Build tool only. The signing credential arrives over stdin and is not part of the APK. */
public final class Sign {
    public static void main(String[] args) throws Exception {
        DataInputStream input = new DataInputStream(System.in);
        char[] password = new String(input.readNBytes(64), "US-ASCII").toCharArray();
        KeyStore keys = KeyStore.getInstance("PKCS12");
        keys.load(input, password);
        X509Certificate cert = (X509Certificate) keys.getCertificate("era");
        ApkSigner.SignerConfig signer = new ApkSigner.SignerConfig.Builder("era",
            (PrivateKey) keys.getKey("era", password), List.of(cert)).build();
        File out = new File(args[1]);
        new ApkSigner.Builder(List.of(signer)).setMinSdkVersion(26)
            .setV1SigningEnabled(false).setV2SigningEnabled(true).setV3SigningEnabled(true)
            .setV4SigningEnabled(false).setInputApk(new File(args[0])).setOutputApk(out).build().sign();
        ApkVerifier.Result check = new ApkVerifier.Builder(out).setMinCheckedPlatformVersion(26).build().verify();
        if (!check.isVerified() || !check.isVerifiedUsingV2Scheme() || !check.isVerifiedUsingV3Scheme()
                || !check.getSignerCertificates().equals(List.of(cert)))
            throw new IOException("APK verification failed: " + check.getErrors());
        System.out.println("APK verified (v2 + v3).");
    }
}
