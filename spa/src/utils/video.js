import { framesToSeconds } from "./media.js";

export function isVideoFile(file) {
  return (file?.type || "").startsWith("video/") || /\.(mp4|mov|mkv|webm|avi|m4v)$/i.test(file?.name || "");
}

export function formatMinSec(seconds) {
  const s = Math.max(0, Number(seconds) || 0);
  const m = Math.floor(s / 60);
  const r = s - m * 60;
  return m > 0 ? `${m}:${r.toFixed(1).padStart(4, "0")}` : `${r.toFixed(1)}s`;
}

export function formatClipTime(frames, frameRate) {
  return formatMinSec(framesToSeconds(frames, frameRate));
}

export function probeVideoFile(file) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const video = document.createElement("video");
    let done = false;
    const finish = (err, result) => {
      if (done) return;
      done = true;
      URL.revokeObjectURL(url);
      if (err) reject(err);
      else resolve(result);
    };
    video.preload = "metadata";
    video.muted = true;
    video.onloadedmetadata = () => finish(null, {
      duration: Number.isFinite(video.duration) ? video.duration : 0,
      width: video.videoWidth || 0,
      height: video.videoHeight || 0,
    });
    video.onerror = () => finish(new Error("视频元数据读取失败"));
    video.src = url;
  });
}

export function captureVideoThumbnail(file, atSeconds = 0.1) {
  return new Promise((resolve) => {
    const url = URL.createObjectURL(file);
    const video = document.createElement("video");
    let done = false;
    const finish = (value) => {
      if (done) return;
      done = true;
      URL.revokeObjectURL(url);
      resolve(value);
    };
    video.preload = "metadata";
    video.muted = true;
    video.onloadedmetadata = () => {
      const duration = Number(video.duration) || 0;
      const at = Math.min(Math.max(0, atSeconds), Math.max(0, duration - 0.05));
      try {
        video.currentTime = at;
      } catch {
        finish("");
      }
    };
    video.onseeked = () => {
      try {
        const canvas = document.createElement("canvas");
        const ratio = video.videoWidth && video.videoHeight ? video.videoHeight / video.videoWidth : 0.5625;
        canvas.width = 320;
        canvas.height = Math.max(1, Math.round(320 * ratio));
        const ctx = canvas.getContext("2d");
        ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
        finish(canvas.toDataURL("image/jpeg", 0.72));
      } catch {
        finish("");
      }
    };
    video.onerror = () => finish("");
    video.src = url;
  });
}
