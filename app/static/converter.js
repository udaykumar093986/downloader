// File Converter: upload a media file, pick an output format, convert with FFmpeg on the server.
document.addEventListener('DOMContentLoaded', () => {
  const $ = (id) => document.getElementById(id);
  const dropZone = $('convDropZone');
  const fileInput = $('convFileInput');
  const fileCard = $('convFileCard');
  const fileName = $('convFileName');
  const fileMeta = $('convFileMeta');
  const fileIcon = $('convFileIcon');
  const clearBtn = $('convClearBtn');
  const uploadRow = $('convUploadRow');
  const uploadBar = $('convUploadBar');
  const uploadText = $('convUploadText');
  const options = $('convOptions');
  const audioTargets = $('convAudioTargets');
  const videoTargets = $('convVideoTargets');
  const videoGroup = $('convVideoGroup');
  const bitrateWrap = $('convBitrateWrap');
  const bitrate = $('convBitrate');
  const resolutionWrap = $('convResolutionWrap');
  const resolution = $('convResolution');
  const hint = $('convHint');
  const startBtn = $('convStartBtn');
  const startText = $('convStartText');
  const progress = $('convProgress');
  const statusText = $('convStatusText');
  const stats = $('convStats');
  const bar = $('convBar');
  const position = $('convPosition');
  const percentText = $('convPercent');
  const done = $('convDone');
  const doneName = $('convDoneName');
  const saveBtn = $('convSaveBtn');
  const errorBox = $('convError');
  const errorText = $('convErrorText');
  if (!dropZone) return;

  let formats = { audio: [], video: [], max_upload_mb: 300, gif_max_seconds: 60 };
  let upload = null;          // server response for the current file
  let selected = null;        // { id, kind, lossy }
  let xhr = null;
  let sse = null;
  let busy = false;

  const icons = () => { if (window.lucide) lucide.createIcons(); };

  function showError(msg) {
    errorText.textContent = msg;
    errorBox.classList.remove('hidden');
  }
  function hideError() { errorBox.classList.add('hidden'); }

  function formatSize(bytes) {
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
    return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`;
  }

  // ---- Format buttons ------------------------------------------------------
  function targetButton(fmt, kind) {
    const b = document.createElement('button');
    b.type = 'button';
    b.dataset.id = fmt.id;
    b.dataset.kind = kind;
    b.className = 'conv-target px-2 py-2.5 sm:py-2 rounded-lg border border-slate-800 bg-slate-950/60 text-xs font-bold text-slate-300 hover:border-violet-500/50 hover:text-white transition-all disabled:opacity-30 disabled:cursor-not-allowed';
    b.title = fmt.label;
    b.textContent = fmt.id.toUpperCase();
    b.addEventListener('click', () => selectTarget({ id: fmt.id, kind, lossy: !!fmt.lossy }));
    return b;
  }

  function renderTargets() {
    audioTargets.innerHTML = '';
    videoTargets.innerHTML = '';
    formats.audio.forEach((f) => audioTargets.appendChild(targetButton(f, 'audio')));
    formats.video.forEach((f) => videoTargets.appendChild(targetButton(f, 'video')));
  }

  function selectTarget(t) {
    if (busy) return;
    selected = t;
    document.querySelectorAll('.conv-target').forEach((b) => {
      const on = b.dataset.id === t.id;
      b.classList.toggle('border-violet-500', on);
      b.classList.toggle('bg-violet-600/20', on);
      b.classList.toggle('text-white', on);
    });
    bitrateWrap.classList.toggle('hidden', !(t.kind === 'audio' && t.lossy));
    resolutionWrap.classList.toggle('hidden', t.kind !== 'video');
    updateHint();
    startBtn.disabled = !upload;
    startText.textContent = `Convert to ${t.id.toUpperCase()}`;
  }

  function updateHint() {
    if (!selected) { hint.textContent = ''; return; }
    const msgs = [];
    if (selected.id === 'gif') msgs.push(`GIFs use the first ${formats.gif_max_seconds} seconds, without sound.`);
    if (selected.kind === 'audio' && !selected.lossy) msgs.push('Lossless format: files will be larger than the original.');
    if (selected.kind === 'video' && selected.id !== 'gif' && upload && upload.has_video) {
      if (resolution.value === 'original' && ['mp4', 'mov', 'mkv'].includes(selected.id)) {
        msgs.push('If the video is already compatible it is repackaged instantly without quality loss.');
      } else {
        msgs.push('Re-encoding video can take a while for long files.');
      }
    }
    hint.textContent = msgs.join(' ');
  }
  resolution.addEventListener('change', updateHint);

  // Lucide swaps <i> for <svg>, so re-render the icon inside its wrapper
  function setFileIcon(name) {
    fileIcon.innerHTML = `<i data-lucide="${name}" class="w-4 h-4 text-violet-400"></i>`;
    icons();
  }

  // ---- File selection & upload ---------------------------------------------
  function resetAll() {
    if (xhr) { xhr.abort(); xhr = null; }
    if (sse) { sse.close(); sse = null; }
    busy = false;
    upload = null;
    selected = null;
    fileInput.value = '';
    fileCard.classList.add('hidden');
    options.classList.add('hidden');
    progress.classList.add('hidden');
    dropZone.classList.remove('hidden');
    hideError();
    document.querySelectorAll('.conv-target').forEach((b) => {
      b.disabled = false;
      b.classList.remove('border-violet-500', 'bg-violet-600/20', 'text-white');
    });
    startBtn.disabled = true;
    startText.textContent = 'Select an output format';
  }

  function handleFile(file) {
    if (!file) return;
    resetAll();
    const maxBytes = formats.max_upload_mb * 1024 * 1024;
    if (file.size > maxBytes) {
      showError(`This file is ${formatSize(file.size)}. The limit is ${formats.max_upload_mb} MB.`);
      return;
    }

    dropZone.classList.add('hidden');
    fileCard.classList.remove('hidden');
    uploadRow.classList.remove('hidden');
    fileName.textContent = file.name;
    fileMeta.textContent = formatSize(file.size);
    setFileIcon((file.type || '').startsWith('audio') ? 'file-audio' : 'file-video');
    uploadBar.style.width = '0%';
    uploadText.textContent = 'Uploading 0%';

    xhr = new XMLHttpRequest();
    xhr.open('POST', `/api/convert/upload?filename=${encodeURIComponent(file.name)}`);
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      const pct = Math.round((e.loaded / e.total) * 100);
      uploadBar.style.width = `${pct}%`;
      uploadText.textContent = pct < 100 ? `Uploading ${pct}%` : 'Reading file…';
    };
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText); } catch (e) {}
      const ok = xhr.status >= 200 && xhr.status < 300;
      xhr = null;
      if (ok && data.upload_id) {
        onUploaded(data, file);
      } else {
        resetAll();
        showError(data.detail || 'Upload failed. Please try again.');
      }
    };
    xhr.onerror = () => {
      xhr = null;
      resetAll();
      showError('Upload failed. Check your connection and try again.');
    };
    xhr.send(file);
  }

  function onUploaded(data, file) {
    upload = data;
    uploadRow.classList.add('hidden');
    const parts = [data.size_str || formatSize(file.size)];
    if (data.duration_str) parts.push(data.duration_str);
    if (data.has_video && data.width) parts.push(`${data.width}×${data.height}`);
    const codecs = [data.video_codec, data.audio_codec].filter(Boolean).join(' + ');
    if (codecs) parts.push(codecs);
    fileMeta.textContent = parts.join(' • ');
    setFileIcon(data.has_video ? 'file-video' : 'file-audio');

    // Disable formats the file can't produce
    audioTargets.querySelectorAll('button').forEach((b) => { b.disabled = !data.has_audio; });
    videoTargets.querySelectorAll('button').forEach((b) => { b.disabled = !data.has_video; });
    videoGroup.classList.toggle('hidden', !data.has_video);
    options.classList.remove('hidden');

    // Sensible default: video -> MP3 (the most common request), audio -> MP3
    const def = data.has_audio ? formats.audio.find((f) => f.id === 'mp3') : formats.video.find((f) => f.id === 'mp4');
    if (def) selectTarget({ id: def.id, kind: data.has_audio ? 'audio' : 'video', lossy: !!def.lossy });
  }

  fileInput.addEventListener('change', () => handleFile(fileInput.files[0]));
  clearBtn.addEventListener('click', resetAll);

  ['dragenter', 'dragover'].forEach((ev) => dropZone.addEventListener(ev, (e) => {
    e.preventDefault();
    dropZone.classList.add('border-violet-500', 'bg-violet-600/10');
  }));
  ['dragleave', 'drop'].forEach((ev) => dropZone.addEventListener(ev, (e) => {
    e.preventDefault();
    dropZone.classList.remove('border-violet-500', 'bg-violet-600/10');
  }));
  dropZone.addEventListener('drop', (e) => handleFile(e.dataTransfer.files[0]));

  // ---- Conversion ----------------------------------------------------------
  function setBusy(on) {
    busy = on;
    startBtn.disabled = on || !upload || !selected;
    clearBtn.disabled = on;
    document.querySelectorAll('.conv-target').forEach((b) => b.classList.toggle('pointer-events-none', on));
    bitrate.disabled = on;
    resolution.disabled = on;
  }

  startBtn.addEventListener('click', async () => {
    if (!upload || !selected || busy) return;
    hideError();
    setBusy(true);
    progress.classList.remove('hidden');
    done.classList.add('hidden');
    bar.style.width = '0%';
    bar.style.backgroundColor = '';
    percentText.textContent = '0%';
    statusText.textContent = 'Starting…';
    stats.textContent = '--';
    position.textContent = '--';
    progress.scrollIntoView({ behavior: 'smooth', block: 'nearest' });

    try {
      const resp = await fetch('/api/convert', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          upload_id: upload.upload_id,
          target: selected.id,
          audio_bitrate: bitrate.value,
          resolution: resolution.value,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        if (resp.status === 404) { resetAll(); }
        throw new Error(data.detail || 'Could not start the conversion.');
      }
      follow(data.task_id);
    } catch (err) {
      setBusy(false);
      progress.classList.add('hidden');
      showError(err.message);
    }
  });

  function follow(taskId) {
    if (sse) sse.close();
    sse = new EventSource(`/api/progress/${taskId}/events`);
    sse.onmessage = (event) => {
      let d;
      try { d = JSON.parse(event.data); } catch (e) { return; }
      const pct = Math.min(100, Math.max(0, d.percent || 0));
      bar.style.width = `${pct}%`;
      percentText.textContent = `${pct}%`;

      if (d.status === 'queued') {
        statusText.textContent = 'Waiting for a free converter…';
      } else if (d.status === 'converting') {
        statusText.textContent = `Converting to ${selected.id.toUpperCase()}…`;
        const s = [d.speed_str, d.eta_str ? `ETA ${d.eta_str}` : null].filter(Boolean).join(' • ');
        stats.textContent = s || '--';
        position.textContent = d.downloaded_str ? `${d.downloaded_str}${d.total_str ? ' / ' + d.total_str : ''}` : '--';
      } else if (d.status === 'completed') {
        sse.close(); sse = null;
        setBusy(false);
        statusText.textContent = 'Done!';
        stats.textContent = 'Ready';
        position.textContent = d.total_str || '';
        done.classList.remove('hidden');
        doneName.textContent = d.filename || 'converted file';
        saveBtn.href = d.download_url || '#';
        saveBtn.setAttribute('download', d.filename || '');
        startText.textContent = 'Convert to another format';
        icons();

        if (d.download_url) {
          const a = document.createElement('a');
          a.href = d.download_url;
          a.download = d.filename || '';
          document.body.appendChild(a);
          a.click();
          a.remove();
        }
        if (window.omniHistory && d.filename) {
          window.omniHistory.save(d.filename);
          window.omniHistory.reload();
        }
      } else if (d.status === 'failed') {
        sse.close(); sse = null;
        setBusy(false);
        statusText.textContent = 'Conversion failed';
        bar.style.backgroundColor = '#ef4444';
        showError(d.error || 'The conversion failed.');
      }
    };
    sse.onerror = () => {
      if (sse) { sse.close(); sse = null; }
      if (busy) {
        setBusy(false);
        showError('Lost connection to the server while converting. Check your History in a moment.');
      }
    };
  }

  // ---- Boot ----------------------------------------------------------------
  fetch('/api/convert/formats')
    .then((r) => r.json())
    .then((data) => {
      formats = data;
      $('convLimitNote').textContent = `Max ${data.max_upload_mb} MB`;
      renderTargets();
    })
    .catch(() => showError('The converter is unavailable right now.'));
});
