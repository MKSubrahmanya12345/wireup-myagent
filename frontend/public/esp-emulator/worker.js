// Adapted from esp-emulator v0.48.0 www/worker.js (Apache-2.0; see pkg/LICENSE).
// WireUp: embedded-ROM boot, C3/S3 only, bounded batches. Guest Wi-Fi frames are relayed by the host page; no bridge logic runs in this worker.

let wasm = null;
let emulator = null;
let running = false;
const BATCH_SIZE = 50000;
const SNAPSHOT_INTERVAL_MS = 150;
let lastSnapshot = 0;

function fail(error) {
    running = false;
    postMessage({ type: 'error', message: String(error?.message ?? error) });
}

self.onerror = (message) => fail(`Worker error: ${message}`);
self.onunhandledrejection = (event) => fail(`Worker promise rejected: ${event.reason}`);

async function initWasm() {
    try {
        const { default: init, WasmEmulator } = await import('/esp-emulator/pkg/esp_emu.js');
        await init();
        wasm = { WasmEmulator };
        postMessage({ type: 'ready' });
    } catch (error) {
        fail(`Failed to init WASM: ${error}`);
    }
}

function machineInfo() {
    return {
        pc: emulator.pc(),
        isXtensa: emulator.is_xtensa(),
        numHarts: emulator.num_harts(),
        cyclesPerUs: emulator.cycles_per_us(),
    };
}

function handleLoad(msg) {
    if (!wasm) throw new Error('WASM is not ready.');
    if (msg.chip !== 'esp32c3' && msg.chip !== 'esp32s3') throw new Error('Only ESP32-C3 and ESP32-S3 are supported.');
    running = false;
    emulator?.free();
    emulator = new wasm.WasmEmulator(msg.chip);
    if (!emulator.has_default_rom()) throw new Error(`No embedded ROM for ${msg.chip}.`);
    emulator.load_default_rom();
    emulator.set_boot_from_rom(true);
    if (msg.network?.ssid) {
        // Apply the selected AP security profile through the pinned v0.48.0 API.
        // Keep the legacy fallback for locally replaced/older wasm packages.
        if (typeof emulator.set_wifi_auth === 'function') {
            emulator.set_wifi_auth(
                msg.network.ssid,
                msg.network.password || '',
                msg.network.auth || 'wpa2-psk',
                msg.network.saePwe || 'both',
            );
        } else {
            emulator.set_wifi_config(msg.network.ssid, msg.network.password || '');
        }
    }
    emulator.load_firmware(new Uint8Array(msg.firmware));
    postMessage({ type: 'loaded', chip: msg.chip, ...machineInfo() });
    sendSnapshot(true);
}

self.onmessage = async ({ data: msg }) => {
    try {
        switch (msg.type) {
            case 'init':
                if (!wasm) await initWasm();
                break;
            case 'load':
                handleLoad(msg);
                break;
            case 'start':
                if (!emulator) throw new Error('Firmware is not loaded.');
                if (!running) {
                    running = true;
                    runLoop();
                }
                break;
            case 'uart_input':
                if (!emulator) throw new Error('Firmware is not loaded.');
                emulator.uart_input(new Uint8Array(msg.data));
                break;
            case 'gpio_input':
                if (!emulator) throw new Error('Firmware is not loaded.');
                emulator.gpio_set_input(msg.pin, !!msg.high);
                break;
            case 'wifi_rx':
                if (!emulator) throw new Error('Firmware is not loaded.');
                if (!(msg.frame instanceof ArrayBuffer) || msg.frame.byteLength < 14 || msg.frame.byteLength > 9216) {
                    throw new Error('Wi-Fi RX requires one bounded Ethernet frame.');
                }
                emulator.wifi_rx_push(new Uint8Array(msg.frame));
                break;
            default:
                throw new Error(`Unsupported worker command: ${msg.type}`);
        }
    } catch (error) {
        fail(error);
    }
};

function runLoop() {
    if (!running || !emulator) return;
    try {
        const startTime = performance.now();
        let allOutput = '';
        let nextDelay = 0;
        while (running) {
            allOutput += emulator.run_batch(BATCH_SIZE);
            if (emulator.needs_restart()) {
                if (allOutput) postMessage({ type: 'uart_output', data: allOutput });
                allOutput = '';
                emulator.restart();
                postMessage({ type: 'uart_output', data: '\r\n' });
                postMessage({ type: 'restarted', ...machineInfo() });
                sendSnapshot(true);
                break;
            }
            // Keep guest Ethernet packets available to the browser network adapter.
            // ESP-EMU returns one length-prefixed Ethernet batch; the main thread
            // validates/summarizes it before a bridge is allowed to consume it.
            const wifiBatch = emulator.wifi_tx_drain();
            if (wifiBatch.length > 256 * 1024) {
                postMessage({ type: 'wifi_drop' });
            } else if (wifiBatch.length) {
                const frames = wifiBatch.slice();
                postMessage({ type: 'wifi_tx', frames: frames.buffer }, [frames.buffer]);
            }
            const drift = emulator.throttle_delay_ms(performance.now());
            if (drift > 0) {
                nextDelay = drift;
                break;
            }
            if (performance.now() - startTime > 12) break;
        }
        if (allOutput) postMessage({ type: 'uart_output', data: allOutput });
        postMessage({ type: 'status', cycles: emulator.cycles(), ...machineInfo() });
        sendSnapshot(false);
        if (running) setTimeout(runLoop, nextDelay);
    } catch (error) {
        fail(error);
    }
}

function sendSnapshot(force) {
    if (!emulator) return;
    const now = performance.now();
    if (!force && now - lastSnapshot < SNAPSHOT_INTERVAL_MS) return;
    lastSnapshot = now;
    postMessage({
        type: 'snapshot',
        // v0.48.0: [out_lo, out_hi, enable_lo, enable_hi]; no input/pull readback.
        gpio: Array.from(emulator.gpio_state()),
        cycles: emulator.cycles(),
        cyclesPerUs: emulator.cycles_per_us(),
    });
}
