package com.prxvoidborn.mypcremote.agy;

import android.Manifest;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.ImageFormat;
import android.graphics.Matrix;
import android.graphics.RectF;
import android.graphics.SurfaceTexture;
import android.graphics.drawable.GradientDrawable;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.Image;
import android.media.ImageReader;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Looper;
import android.util.Log;
import android.util.Size;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.Surface;
import android.view.TextureView;
import android.view.View;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

import com.google.zxing.BarcodeFormat;
import com.google.zxing.BinaryBitmap;
import com.google.zxing.DecodeHintType;
import com.google.zxing.MultiFormatReader;
import com.google.zxing.PlanarYUVLuminanceSource;
import com.google.zxing.Result;
import com.google.zxing.common.HybridBinarizer;

import java.nio.ByteBuffer;
import java.util.Arrays;
import java.util.Collections;
import java.util.EnumMap;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Modern Camera2 + TextureView offline QR scanner for MyPC Remote AGY.
 * Avoids Android 14 legacy Camera1 / SurfaceView black-preview issues completely.
 *
 * Developed by PRxVoidBorn.
 */
public class ScanActivity extends Activity {
    private static final String TAG = "MyPCScan";
    private static final int REQ_CAMERA = 2001;

    private TextureView textureView;
    private TextView statusText;
    private CameraDevice cameraDevice;
    private CameraCaptureSession captureSession;
    private ImageReader imageReader;
    private HandlerThread bgThread;
    private Handler bgHandler;
    private Size previewSize = new Size(1280, 720);
    private int sensorOrientation = 90;

    private MultiFormatReader reader;
    private final AtomicBoolean decoding = new AtomicBoolean(false);
    private final AtomicBoolean done = new AtomicBoolean(false);
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private long lastDecodeMs = 0L;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        reader = new MultiFormatReader();
        Map<DecodeHintType, Object> hints = new EnumMap<>(DecodeHintType.class);
        hints.put(DecodeHintType.POSSIBLE_FORMATS, Collections.singletonList(BarcodeFormat.QR_CODE));
        hints.put(DecodeHintType.TRY_HARDER, Boolean.TRUE);
        reader.setHints(hints);

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);

        textureView = new TextureView(this);
        root.addView(textureView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));

        // Emerald aiming frame
        View reticle = new View(this);
        GradientDrawable box = new GradientDrawable();
        box.setColor(Color.TRANSPARENT);
        box.setStroke(dp(3), Color.parseColor("#22c55e"));
        box.setCornerRadius(dp(6));
        reticle.setBackground(box);
        int rSize = dp(240);
        root.addView(reticle, new FrameLayout.LayoutParams(rSize, rSize, Gravity.CENTER));

        // Top bar
        LinearLayout topBar = new LinearLayout(this);
        topBar.setOrientation(LinearLayout.VERTICAL);
        topBar.setPadding(dp(20), dp(42), dp(20), dp(16));
        topBar.setBackgroundColor(Color.parseColor("#AA000000"));
        TextView title = new TextView(this);
        title.setText("Scan PC Pairing QR");
        title.setTextColor(Color.WHITE);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 19);
        title.setGravity(Gravity.CENTER);
        statusText = new TextView(this);
        statusText.setText("Point at the QR code in MyPC Remote on Windows");
        statusText.setTextColor(Color.parseColor("#b2bfb8"));
        statusText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        statusText.setGravity(Gravity.CENTER);
        statusText.setPadding(0, dp(6), 0, 0);
        topBar.addView(title);
        topBar.addView(statusText);
        root.addView(topBar, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.TOP));

        // Cancel button
        Button cancelBtn = new Button(this);
        cancelBtn.setText("Cancel");
        cancelBtn.setAllCaps(false);
        cancelBtn.setTextColor(Color.WHITE);
        GradientDrawable btnBg = new GradientDrawable();
        btnBg.setColor(Color.parseColor("#CC121619"));
        btnBg.setStroke(dp(1), Color.parseColor("#2a3545"));
        btnBg.setCornerRadius(dp(6));
        cancelBtn.setBackground(btnBg);
        cancelBtn.setOnClickListener(v -> finish());
        FrameLayout.LayoutParams blp = new FrameLayout.LayoutParams(dp(160), dp(46), Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL);
        blp.bottomMargin = dp(42);
        root.addView(cancelBtn, blp);

        setContentView(root);
    }

    private int dp(int v) {
        return Math.round(TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics()));
    }

    @Override
    protected void onResume() {
        super.onResume();
        startBgThread();
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, REQ_CAMERA);
            return;
        }
        if (textureView.isAvailable()) {
            openCamera(textureView.getWidth(), textureView.getHeight());
        } else {
            textureView.setSurfaceTextureListener(surfaceListener);
        }
    }

    @Override
    protected void onPause() {
        closeCamera();
        stopBgThread();
        super.onPause();
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        if (requestCode == REQ_CAMERA) {
            if (grantResults.length > 0 && grantResults[0] == PackageManager.PERMISSION_GRANTED) {
                if (textureView.isAvailable()) {
                    openCamera(textureView.getWidth(), textureView.getHeight());
                } else {
                    textureView.setSurfaceTextureListener(surfaceListener);
                }
            } else {
                statusText.setText("Camera permission denied. Use Manual Address.");
            }
        }
    }

    private final TextureView.SurfaceTextureListener surfaceListener = new TextureView.SurfaceTextureListener() {
        @Override
        public void onSurfaceTextureAvailable(SurfaceTexture surface, int width, int height) {
            if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
                openCamera(width, height);
            }
        }

        @Override
        public void onSurfaceTextureSizeChanged(SurfaceTexture surface, int width, int height) {
            configureTransform(width, height);
        }

        @Override
        public boolean onSurfaceTextureDestroyed(SurfaceTexture surface) {
            return true;
        }

        @Override
        public void onSurfaceTextureUpdated(SurfaceTexture surface) {}
    };

    private void startBgThread() {
        if (bgThread != null) return;
        bgThread = new HandlerThread("MyPCCameraBG");
        bgThread.start();
        bgHandler = new Handler(bgThread.getLooper());
    }

    private void stopBgThread() {
        if (bgThread == null) return;
        bgThread.quitSafely();
        try {
            bgThread.join(500);
        } catch (InterruptedException ignored) {}
        bgThread = null;
        bgHandler = null;
    }

    private void openCamera(int viewWidth, int viewHeight) {
        if (cameraDevice != null || done.get()) return;
        CameraManager mgr = (CameraManager) getSystemService(Context.CAMERA_SERVICE);
        if (mgr == null) {
            statusText.setText("Camera service unavailable.");
            return;
        }
        try {
            String backId = null;
            for (String id : mgr.getCameraIdList()) {
                CameraCharacteristics ch = mgr.getCameraCharacteristics(id);
                Integer facing = ch.get(CameraCharacteristics.LENS_FACING);
                if (facing != null && facing == CameraCharacteristics.LENS_FACING_BACK) {
                    backId = id;
                    Integer orient = ch.get(CameraCharacteristics.SENSOR_ORIENTATION);
                    if (orient != null) sensorOrientation = orient;
                    StreamConfigurationMap map = ch.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
                    if (map != null) {
                        Size[] sizes = map.getOutputSizes(SurfaceTexture.class);
                        if (sizes != null && sizes.length > 0) {
                            previewSize = chooseBestSize(sizes, 1280, 720);
                        }
                    }
                    break;
                }
            }
            if (backId == null) {
                statusText.setText("No rear camera found.");
                return;
            }
            configureTransform(viewWidth, viewHeight);
            Size analysisSize = new Size(Math.min(previewSize.getWidth(), 1280), Math.min(previewSize.getHeight(), 720));
            imageReader = ImageReader.newInstance(analysisSize.getWidth(), analysisSize.getHeight(), ImageFormat.YUV_420_888, 2);
            imageReader.setOnImageAvailableListener(this::onImageAvailable, bgHandler);

            Log.i(TAG, "Opening Camera2 id=" + backId + " preview=" + previewSize + " orient=" + sensorOrientation);
            mgr.openCamera(backId, stateCallback, bgHandler);
        } catch (SecurityException se) {
            statusText.setText("Camera permission required.");
        } catch (Exception e) {
            Log.e(TAG, "openCamera failed", e);
            statusText.setText("Camera error: " + e.getMessage());
        }
    }

    private Size chooseBestSize(Size[] sizes, int maxW, int maxH) {
        Size best = sizes[0];
        long bestScore = Long.MAX_VALUE;
        for (Size s : sizes) {
            if (s.getWidth() > 1920 || s.getHeight() > 1080) continue;
            long score = Math.abs((long) s.getWidth() - maxW) + Math.abs((long) s.getHeight() - maxH);
            if (score < bestScore) {
                bestScore = score;
                best = s;
            }
        }
        return best;
    }

    private void configureTransform(int viewWidth, int viewHeight) {
        if (textureView == null || viewWidth <= 0 || viewHeight <= 0) return;
        float previewW = previewSize.getHeight(); // Portrait swap
        float previewH = previewSize.getWidth();
        float scaleX = viewWidth / previewW;
        float scaleY = viewHeight / previewH;
        float scale = Math.max(scaleX, scaleY); // center-crop fill
        float scaledW = previewW * scale;
        float scaledH = previewH * scale;
        Matrix matrix = new Matrix();
        float cx = viewWidth / 2f;
        float cy = viewHeight / 2f;
        matrix.setScale(scaledW / viewWidth, scaledH / viewHeight, cx, cy);
        textureView.setTransform(matrix);
    }

    private final CameraDevice.StateCallback stateCallback = new CameraDevice.StateCallback() {
        @Override
        public void onOpened(CameraDevice camera) {
            cameraDevice = camera;
            createPreviewSession();
        }

        @Override
        public void onDisconnected(CameraDevice camera) {
            camera.close();
            cameraDevice = null;
        }

        @Override
        public void onError(CameraDevice camera, int error) {
            Log.e(TAG, "CameraDevice error=" + error);
            camera.close();
            cameraDevice = null;
            mainHandler.post(() -> statusText.setText("Camera error (" + error + "). Close & retry."));
        }
    };

    private void createPreviewSession() {
        if (cameraDevice == null || !textureView.isAvailable()) return;
        try {
            SurfaceTexture st = textureView.getSurfaceTexture();
            st.setDefaultBufferSize(previewSize.getWidth(), previewSize.getHeight());
            Surface previewSurface = new Surface(st);
            Surface readerSurface = imageReader.getSurface();

            final CaptureRequest.Builder req = cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
            req.addTarget(previewSurface);
            req.addTarget(readerSurface);
            req.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE);
            req.set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_ON);

            cameraDevice.createCaptureSession(
                    Arrays.asList(previewSurface, readerSurface),
                    new CameraCaptureSession.StateCallback() {
                        @Override
                        public void onConfigured(CameraCaptureSession session) {
                            if (cameraDevice == null) return;
                            captureSession = session;
                            try {
                                session.setRepeatingRequest(req.build(), null, bgHandler);
                                Log.i(TAG, "Camera2 preview ACTIVE");
                            } catch (CameraAccessException e) {
                                Log.e(TAG, "setRepeatingRequest failed", e);
                            }
                        }

                        @Override
                        public void onConfigureFailed(CameraCaptureSession session) {
                            mainHandler.post(() -> statusText.setText("Camera preview config failed."));
                        }
                    },
                    bgHandler
            );
        } catch (Exception e) {
            Log.e(TAG, "createPreviewSession failed", e);
            mainHandler.post(() -> statusText.setText("Preview error: " + e.getMessage()));
        }
    }

    private void onImageAvailable(ImageReader ir) {
        Image img = ir.acquireLatestImage();
        if (img == null) return;
        try {
            if (done.get()) return;
            long now = System.currentTimeMillis();
            if (now - lastDecodeMs < 130 || !decoding.compareAndSet(false, true)) return;
            lastDecodeMs = now;

            try {
                Image.Plane yPlane = img.getPlanes()[0];
                ByteBuffer buf = yPlane.getBuffer();
                int rowStride = yPlane.getRowStride();
                int w = img.getWidth();
                int h = img.getHeight();
                byte[] yBytes = new byte[w * h];
                for (int row = 0; row < h; row++) {
                    buf.position(row * rowStride);
                    buf.get(yBytes, row * w, Math.min(w, buf.remaining()));
                }

                // Decode center square first, then full frame fallback
                int cw = Math.min(w, h) * 3 / 4;
                int left = (w - cw) / 2;
                int top = (h - cw) / 2;
                Result res = tryDecode(new PlanarYUVLuminanceSource(yBytes, w, h, left, top, cw, cw, false));
                if (res == null) {
                    res = tryDecode(new PlanarYUVLuminanceSource(yBytes, w, h, 0, 0, w, h, false));
                }
                if (res != null) {
                    handleQrText(res.getText());
                }
            } finally {
                decoding.set(false);
            }
        } catch (Exception e) {
            Log.w(TAG, "decode frame error", e);
        } finally {
            img.close();
        }
    }

    private Result tryDecode(PlanarYUVLuminanceSource source) {
        try {
            return reader.decodeWithState(new BinaryBitmap(new HybridBinarizer(source)));
        } catch (Exception e) {
            return null;
        } finally {
            reader.reset();
        }
    }

    private void handleQrText(final String raw) {
        if (raw == null || !raw.startsWith("mypcremote://pair?")) {
            mainHandler.post(() -> statusText.setText("Not a MyPC Remote pairing QR code."));
            return;
        }
        Uri uri = Uri.parse(raw);
        final String origin = uri.getQueryParameter("origin");
        final String code = uri.getQueryParameter("code");
        final String pin = uri.getQueryParameter("pin");
        final String expStr = uri.getQueryParameter("exp");
        if (origin == null || !origin.startsWith("https://") || code == null || pin == null || pin.length() < 64) {
            mainHandler.post(() -> statusText.setText("Incomplete QR code. Press New code on PC."));
            return;
        }
        if (expStr != null) {
            try {
                if (System.currentTimeMillis() / 1000L > Long.parseLong(expStr)) {
                    mainHandler.post(() -> statusText.setText("QR code expired. Press New code on PC."));
                    return;
                }
            } catch (NumberFormatException ignored) {}
        }
        if (!done.compareAndSet(false, true)) return;
        Log.i(TAG, "QR decoded OK origin=" + origin);
        mainHandler.post(() -> {
            closeCamera();
            Intent out = new Intent();
            out.putExtra("origin", origin);
            out.putExtra("code", code);
            out.putExtra("pin", pin);
            setResult(RESULT_OK, out);
            finish();
        });
    }

    private void closeCamera() {
        if (captureSession != null) {
            try { captureSession.close(); } catch (Exception ignored) {}
            captureSession = null;
        }
        if (cameraDevice != null) {
            try { cameraDevice.close(); } catch (Exception ignored) {}
            cameraDevice = null;
        }
        if (imageReader != null) {
            try { imageReader.close(); } catch (Exception ignored) {}
            imageReader = null;
        }
    }
}
