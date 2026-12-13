// Murdock Dunkin V2 — Frontend (audio-reactive portal, Vosk-driven via desktop.py)
const orb = document.getElementById('orb');
const transcript = document.getElementById('transcript');

// Append a transcript line (user / murdock) and auto-fade after a while
function addTranscript(role, text) {
    if (!transcript || !text) return;
    const div = document.createElement('div');
    div.className = `line ${role}`;
    div.textContent = (role === 'user' ? 'Du: ' : 'Murdock: ') + text;
    transcript.prepend(div);
    // Auto-fade after 12s and remove after fade
    setTimeout(() => {
        div.classList.add('fade');
        setTimeout(() => div.remove(), 1400);
    }, 12000);
    // Cap to ~6 entries on screen
    while (transcript.children.length > 6) {
        transcript.lastElementChild.remove();
    }
}

// Streaming pipeline: server splits Murdock's reply into sentence chunks. The
// first chunk creates a fresh murdock line, subsequent chunks append into it so
// the on-screen transcript reads as one assistant turn — not N fragments.
function appendToCurrentMurdock(text) {
    if (!transcript || !text) return false;
    const top = transcript.firstElementChild;
    if (!top || !top.classList.contains('murdock')) return false;
    top.textContent += ' ' + text;
    return true;
}


// ?mute=1 in URL disables TTS playback for this view (use for the OBS source
// when audio also plays on the desktop window, to avoid double audio).
const MUTE = new URLSearchParams(location.search).get('mute') === '1';

let ws;
let audioQueue = [];
let isPlaying = false;
let audioUnlocked = false;
let currentAudio = null; // reference fuer barge-in interrupt
// streamActive is true between chunk_seq=0 and response_end; while set, playNext
// won't flip the orb back to 'idle' if the queue temporarily drains between
// chunks — keeps the orb continuously 'speaking' for a multi-sentence reply.
let streamActive = false;

let audioCtx;
function getCtx() {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
    return audioCtx;
}

// --- Real-time arc/portal intensity, driven by audio amplitude (0..1) ---
let intensity = 0;
let intensityRAF = null;
let lastWrittenIntensity = -1;

function setIntensity(v) {
    intensity = Math.max(0, Math.min(1, v));
    // Only push to CSS when change is meaningful — avoids 60Hz layer recomposites.
    if (Math.abs(intensity - lastWrittenIntensity) >= 0.06) {
        orb.style.setProperty('--intensity', intensity.toFixed(2));
        lastWrittenIntensity = intensity;
    }
}

function startIntensityFrom(analyser) {
    const buf = new Uint8Array(analyser.fftSize);
    cancelAnimationFrame(intensityRAF);
    let smoothed = 0;
    let frame = 0;
    const tick = () => {
        // Sample every 3rd frame (~20Hz)
        if (frame++ % 3 === 0) {
            analyser.getByteTimeDomainData(buf);
            let sum = 0;
            for (let i = 0; i < buf.length; i++) {
                const x = (buf[i] - 128) / 128;
                sum += x * x;
            }
            const rms = Math.sqrt(sum / buf.length);
            const target = Math.min(1, rms * 4.5);
            smoothed = smoothed * 0.6 + target * 0.4;
            setIntensity(smoothed);
        }
        intensityRAF = requestAnimationFrame(tick);
    };
    tick();
}

function stopIntensity() {
    cancelAnimationFrame(intensityRAF);
    intensityRAF = null;
    setIntensity(0);
}

function unlockAudio() {
    if (audioUnlocked) return;
    const silent = new Audio('data:audio/mp3;base64,SUQzBAAAAAAAI1RTU0UAAAAPAAADTGF2ZjU4Ljc2LjEwMAAAAAAAAAAAAAAA//tQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAWGluZwAAAA8AAAACAAABhgC7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7//////////////////////////////////////////////////////////////////8AAAAATGF2YzU4LjEzAAAAAAAAAAAAAAAAJAAAAAAAAAAAAYZNIGPkAAAAAAAAAAAAAAAAAAAA');
    silent.play().then(() => {
        audioUnlocked = true;
        getCtx();
        setupMicAnalyser();
        console.log('[murdock] Audio unlocked');
    }).catch(() => {});
}
document.addEventListener('click', unlockAudio, { once: false });
document.addEventListener('touchstart', unlockAudio, { once: false });
document.addEventListener('keydown', unlockAudio, { once: false });

// Mic analyser (visual reactivity only — real STT happens in Python via Vosk)
let micAnalyser = null;
async function setupMicAnalyser() {
    if (micAnalyser) return;
    try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        const ctx = getCtx();
        const src = ctx.createMediaStreamSource(stream);
        micAnalyser = ctx.createAnalyser();
        micAnalyser.fftSize = 1024;
        src.connect(micAnalyser);
        const buf = new Uint8Array(micAnalyser.fftSize);
        let smoothed = 0;
        let frame = 0;
        const tick = () => {
            // Sample every 4th frame (~15Hz) when idle — no need for high res on mic
            if (!isPlaying && (frame++ % 4 === 0)) {
                micAnalyser.getByteTimeDomainData(buf);
                let sum = 0;
                for (let i = 0; i < buf.length; i++) {
                    const x = (buf[i] - 128) / 128;
                    sum += x * x;
                }
                const rms = Math.sqrt(sum / buf.length);
                const target = rms < 0.025 ? 0 : Math.min(1, (rms - 0.025) * 8);
                smoothed = smoothed * 0.7 + target * 0.3;
                setIntensity(smoothed);
            }
            requestAnimationFrame(tick);
        };
        tick();
    } catch (err) {
        console.warn('[murdock] Mic analyser failed:', err);
    }
}

function connect() {
    ws = new WebSocket(`ws://${location.host}/ws`);
    ws.onopen = () => {
        console.log('[murdock] WebSocket connected');
        setOrbState('idle');
    };
    ws.onmessage = (event) => {
        const data = JSON.parse(event.data);
        if (data.type === 'response') {
            // chunk_seq present → streaming chunk. seq=0 opens a stream (new
            // transcript line + arm streamActive so the orb stays 'speaking'
            // even if a chunk arrives slightly after the previous ends).
            // seq>0 appends into the same line.
            if (typeof data.chunk_seq === 'number') {
                if (data.chunk_seq === 0) {
                    streamActive = true;
                    if (data.text) addTranscript('murdock', data.text);
                } else {
                    if (data.text && !appendToCurrentMurdock(data.text)) {
                        addTranscript('murdock', data.text);
                    }
                }
            } else if (data.text) {
                addTranscript('murdock', data.text);
            }
            if (data.audio && data.audio.length > 0) {
                queueAudio(data.audio, data.audio_format || 'mp3');
            } else if (typeof data.chunk_seq !== 'number') {
                setOrbState('idle');
            }
        } else if (data.type === 'response_end') {
            // Stream finished — clear the gate. If queue is already drained,
            // playNext closes out to idle on its next call (or it already did).
            streamActive = false;
            if (audioQueue.length === 0 && !isPlaying) {
                stopIntensity();
                setOrbState('idle');
            }
        } else if (data.type === 'interrupt') {
            // Live Conversational Repair: barge-in — abort current playback,
            // drop queue, go to idle. Triggered by /interrupt POST von desktop.py
            // wenn der User waehrend Murdock-Sprechen 'halt'/'stop'/'nein' sagt.
            try {
                if (currentAudio) {
                    currentAudio.pause();
                    currentAudio.src = '';
                    currentAudio = null;
                }
            } catch (e) { /* ignore */ }
            audioQueue.length = 0;
            isPlaying = false;
            streamActive = false;
            stopIntensity();
            setOrbState('idle');
            console.log('[murdock] interrupted by barge-in');
        } else if (data.type === 'transcript') {
            // Server-broadcast: every connected view (desktop + OBS source) renders
            // the same line. role is 'user' or 'murdock'.
            if (data.text) addTranscript(data.role || 'user', data.text);
            if (data.role === 'user' && !isPlaying) setOrbState('thinking');
        }
    };
    ws.onclose = () => setTimeout(connect, 3000);
}

function queueAudio(base64Audio, format) {
    audioQueue.push({ data: base64Audio, format: format || 'mp3' });
    if (!isPlaying) playNext();
}

function playNext() {
    if (audioQueue.length === 0) {
        // While streamActive (between chunk_seq=0 and response_end), keep the
        // orb 'speaking' even if we momentarily run out of chunks — prevents a
        // flicker to idle if a later chunk arrives slightly after the previous
        // one finishes playing.
        if (streamActive) {
            isPlaying = false;
            return;
        }
        isPlaying = false;
        stopIntensity();
        setOrbState('idle');
        return;
    }
    isPlaying = true;
    setOrbState('speaking');

    const item = audioQueue.shift();
    const b64 = typeof item === 'string' ? item : item.data;
    const fmt = typeof item === 'string' ? 'mp3' : item.format;
    const mime = fmt === 'wav' ? 'audio/wav'
              : fmt === 'opus' ? 'audio/ogg; codecs=opus'
              : 'audio/mpeg';
    const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
    const blob = new Blob([bytes], { type: mime });
    const url = URL.createObjectURL(blob);
    const audio = new Audio(url);
    currentAudio = audio;

    if (MUTE) audio.muted = true;

    try {
        const ctx = getCtx();
        const src = ctx.createMediaElementSource(audio);
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 1024;
        src.connect(analyser);
        // In MUTE mode: don't connect analyser to ctx.destination, so no audible output,
        // but the analyser still receives the data for the visual reactivity.
        if (!MUTE) analyser.connect(ctx.destination);
        startIntensityFrom(analyser);
    } catch (e) {
        console.warn('[murdock] analyser hook failed', e);
    }

    // Don't stopIntensity here — playNext will either start a new analyser for
    // the next chunk (which cancels the previous RAF), or run the real end-of-
    // playback cleanup. Stopping here causes a visible intensity flicker between
    // streamed chunks.
    audio.onended = () => { URL.revokeObjectURL(url); playNext(); };
    audio.onerror = () => { URL.revokeObjectURL(url); playNext(); };
    audio.play().catch(err => {
        console.warn('[murdock] Autoplay blocked, waiting for click...');
        setOrbState('idle');
        document.addEventListener('click', function retry() {
            document.removeEventListener('click', retry);
            audio.play().then(() => setOrbState('speaking')).catch(() => playNext());
        });
    });
}

// Called by desktop.py when Vosk recognizes user speech
window.murdockHear = function(text) {
    if (!text) return;
    if (isPlaying) return;  // don't interrupt while Murdock is talking
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    // Transcript line is added by the server's broadcast (so OBS source sees it
    // too). Only flip orb state locally for instant feedback while the network
    // round-trip happens.
    setOrbState('thinking');
    ws.send(JSON.stringify({ text }));
};

// Called by desktop.py to drive orb state from Python (push-to-talk feedback)
window.murdockSetState = function(state) {
    if (isPlaying) return;
    setOrbState(state);
};

function setOrbState(state) { orb.className = state; }

// --- Chat input — Enter sendet wie Sprache ---
const chatform = document.getElementById('chatbar');
const chatinput = document.getElementById('chatinput');
if (chatform && chatinput) {
    chatform.addEventListener('submit', (e) => {
        e.preventDefault();
        const text = chatinput.value.trim();
        if (!text) return;
        chatinput.value = '';
        if (typeof window.murdockHear === 'function') window.murdockHear(text);
    });
    // Verhindere, dass Mausklicks im Input das Window-Drag in desktop.py auslösen.
    chatinput.addEventListener('mousedown', (e) => e.stopPropagation());
}

connect();
unlockAudio();
