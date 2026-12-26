package com.prxvoidborn.mypcremote.agy;

import android.net.http.SslCertificate;

import java.io.ByteArrayInputStream;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.security.cert.Certificate;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.Locale;

import javax.net.ssl.HostnameVerifier;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSession;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;

/**
 * Strict SHA-256 TLS certificate pinning helper.
 * Accepts ONLY certificates whose exact SHA-256 DER digest matches the QR pin.
 * Never silently disables TLS verification.
 *
 * Developed by PRxVoidBorn.
 */
public final class TlsPin {
    private TlsPin() {}

    public static String normalize(String hex) {
        if (hex == null) return "";
        return hex.replace(":", "").replace(" ", "").trim().toLowerCase(Locale.US);
    }

    public static String sha256Hex(byte[] derBytes) throws Exception {
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        byte[] digest = md.digest(derBytes);
        StringBuilder sb = new StringBuilder(digest.length * 2);
        for (byte b : digest) {
            sb.append(String.format(Locale.US, "%02x", b & 0xff));
        }
        return sb.toString();
    }

    public static String formatShort(String hex) {
        String clean = normalize(hex).toUpperCase(Locale.US);
        StringBuilder sb = new StringBuilder();
        int limit = Math.min(clean.length(), 32);
        for (int i = 0; i < limit; i += 4) {
            if (i > 0) sb.append(':');
            sb.append(clean, i, Math.min(i + 4, limit));
        }
        return sb.toString();
    }

    /**
     * Fetch the server's leaf X.509 SHA-256 fingerprint solely for explicit
     * user confirmation during manual pairing. No credentials are sent!
     */
    public static String fetchServerFingerprint(String origin) throws Exception {
        final String[] found = new String[1];
        TrustManager[] probe = new TrustManager[]{
                new X509TrustManager() {
                    @Override
                    public void checkClientTrusted(X509Certificate[] chain, String authType) {}

                    @Override
                    public void checkServerTrusted(X509Certificate[] chain, String authType)
                            throws java.security.cert.CertificateException {
                        if (chain == null || chain.length == 0) {
                            throw new java.security.cert.CertificateException("Empty certificate chain.");
                        }
                        try {
                            found[0] = sha256Hex(chain[0].getEncoded());
                        } catch (Exception e) {
                            throw new java.security.cert.CertificateException(e);
                        }
                    }

                    @Override
                    public X509Certificate[] getAcceptedIssuers() {
                        return new X509Certificate[0];
                    }
                }
        };
        java.net.URL url = new java.net.URL(origin + "/v2/info");
        HttpsURLConnection conn = (HttpsURLConnection) url.openConnection();
        try {
            SSLContext ctx = SSLContext.getInstance("TLS");
            ctx.init(null, probe, new SecureRandom());
            conn.setSSLSocketFactory(ctx.getSocketFactory());
            conn.setHostnameVerifier((h, s) -> true);
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(6000);
            conn.setReadTimeout(6000);
            conn.connect();
            conn.getResponseCode();
        } finally {
            conn.disconnect();
        }
        if (found[0] == null || found[0].length() != 64) {
            throw new SecurityException("Could not read server TLS certificate.");
        }
        return found[0];
    }

    public static boolean matchesSslCertificate(SslCertificate cert, String expectedPinHex) {
        String expected = normalize(expectedPinHex);
        if (expected.length() != 64 || cert == null) return false;
        try {
            byte[] encoded = SslCertificate.saveState(cert).getByteArray("x509-certificate");
            if (encoded == null) return false;
            CertificateFactory cf = CertificateFactory.getInstance("X.509");
            X509Certificate x509 = (X509Certificate) cf.generateCertificate(new ByteArrayInputStream(encoded));
            return constantTimeEquals(sha256Hex(x509.getEncoded()), expected);
        } catch (Exception e) {
            return false;
        }
    }

    public static void applyToConnection(HttpsURLConnection conn, final String expectedPinHex) throws Exception {
        final String expected = normalize(expectedPinHex);
        if (expected.length() != 64) {
            throw new SecurityException("Invalid TLS pin fingerprint.");
        }
        TrustManager[] managers = new TrustManager[]{
                new X509TrustManager() {
                    @Override
                    public void checkClientTrusted(X509Certificate[] chain, String authType) {}

                    @Override
                    public void checkServerTrusted(X509Certificate[] chain, String authType)
                            throws java.security.cert.CertificateException {
                        if (chain == null || chain.length == 0) {
                            throw new java.security.cert.CertificateException("Empty certificate chain.");
                        }
                        try {
                            String actual = sha256Hex(chain[0].getEncoded());
                            if (!constantTimeEquals(actual, expected)) {
                                throw new java.security.cert.CertificateException("TLS certificate pin mismatch.");
                            }
                        } catch (java.security.cert.CertificateException ce) {
                            throw ce;
                        } catch (Exception e) {
                            throw new java.security.cert.CertificateException("TLS pin verification failed.", e);
                        }
                    }

                    @Override
                    public X509Certificate[] getAcceptedIssuers() {
                        return new X509Certificate[0];
                    }
                }
        };
        SSLContext ctx = SSLContext.getInstance("TLS");
        ctx.init(null, managers, new SecureRandom());
        conn.setSSLSocketFactory(ctx.getSocketFactory());
        conn.setHostnameVerifier(new HostnameVerifier() {
            @Override
            public boolean verify(String hostname, SSLSession session) {
                try {
                    Certificate[] certs = session.getPeerCertificates();
                    if (certs == null || certs.length == 0) return false;
                    return constantTimeEquals(sha256Hex(certs[0].getEncoded()), expected);
                } catch (Exception e) {
                    return false;
                }
            }
        });
    }

    private static boolean constantTimeEquals(String a, String b) {
        if (a == null || b == null || a.length() != b.length()) return false;
        int diff = 0;
        for (int i = 0; i < a.length(); i++) {
            diff |= a.charAt(i) ^ b.charAt(i);
        }
        return diff == 0;
    }
}
