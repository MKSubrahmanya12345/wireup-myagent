// Browser WebSerial AVR Flasher (Intel HEX + STK500v1 Optiboot + STK500v2 Mega2560)
//
// Enables real physical USB hardware flashing directly from Chrome/Edge/Opera
// even when WireUp is hosted in the cloud (Vercel + Render), where server-side
// `arduino-cli upload` has no access to the user's local USB ports.

export type AvrBoardProfile = {
  id: string
  name: string
  protocol: 'stk500v1' | 'stk500v2'
  baudRates: number[]
  pageSize: number
  maxFlashBytes: number
  expectedSignature?: [number, number, number]
}

export const AVR_FLASH_PROFILES: Record<string, AvrBoardProfile> = {
  'arduino-uno': {
    id: 'arduino-uno',
    name: 'Arduino Uno (ATmega328P)',
    protocol: 'stk500v1',
    baudRates: [115200],
    pageSize: 128,
    maxFlashBytes: 32_256,
    expectedSignature: [0x1e, 0x95, 0x0f],
  },
  'arduino-nano': {
    id: 'arduino-nano',
    name: 'Arduino Nano (ATmega328P — New & Old Bootloader)',
    protocol: 'stk500v1',
    baudRates: [115200, 57600],
    pageSize: 128,
    maxFlashBytes: 30_720,
    expectedSignature: [0x1e, 0x95, 0x0f],
  },
  'arduino-mega': {
    id: 'arduino-mega',
    name: 'Arduino Mega 2560 (ATmega2560)',
    protocol: 'stk500v2',
    baudRates: [115200],
    pageSize: 256,
    maxFlashBytes: 253_952,
    expectedSignature: [0x1e, 0x98, 0x01],
  },
}

export type FlashPage = {
  byteAddress: number
  data: Uint8Array
}

export type ParsedHexImage = {
  totalBytes: number
  highestAddress: number
  pages: FlashPage[]
}

export type FlashProgress = {
  stage: 'opening' | 'resetting' | 'syncing' | 'writing' | 'verifying' | 'done'
  percent: number
  message: string
  baudRate?: number
  pagesWritten?: number
  totalPages?: number
}

// Minimal WebSerial TypeScript surface so builds pass cleanly on all TS configs
export interface SerialPortLike {
  open(options: { baudRate: number }): Promise<void>
  close(): Promise<void>
  setSignals?(signals: { dataTerminalReady?: boolean; requestToSend?: boolean }): Promise<void>
  getInfo?(): { usbVendorId?: number; usbProductId?: number }
  readable: ReadableStream<Uint8Array> | null
  writable: WritableStream<Uint8Array> | null
}

export function isWebSerialSupported(): boolean {
  return typeof navigator !== 'undefined' && 'serial' in navigator
}

export function supportsBrowserAvrFlash(board: string | undefined | null): boolean {
  return Boolean(board && board in AVR_FLASH_PROFILES)
}

export async function requestBrowserSerialPort(): Promise<SerialPortLike> {
  if (!isWebSerialSupported()) {
    throw new Error('WebSerial is not available in this browser. Open WireUp in Chrome, Edge, or Opera over HTTPS or localhost.')
  }
  const nav = navigator as unknown as { serial: { requestPort: () => Promise<SerialPortLike> } }
  return nav.serial.requestPort()
}

export function formatUsbPortInfo(port: SerialPortLike): string {
  const info = port.getInfo?.()
  if (!info || (info.usbVendorId === undefined && info.usbProductId === undefined)) {
    return 'USB Serial Port'
  }
  const vid = (info.usbVendorId ?? 0).toString(16).padStart(4, '0').toUpperCase()
  const pid = (info.usbProductId ?? 0).toString(16).padStart(4, '0').toUpperCase()
  const vendor =
    info.usbVendorId === 0x2341 || info.usbVendorId === 0x2a03 ? 'Arduino'
    : info.usbVendorId === 0x1a86 ? 'CH340 USB-Serial'
    : info.usbVendorId === 0x10c4 ? 'CP210x USB-Serial'
    : info.usbVendorId === 0x0403 ? 'FTDI USB-Serial'
    : 'USB Device'
  return `${vendor} (${vid}:${pid})`
}

/**
 * Parse an Intel HEX firmware string into fixed-size flash pages padded with 0xFF.
 * Supports record types 00 (Data), 01 (EOF), 02 (Extended Segment), and 04 (Extended Linear).
 */
export function parseIntelHex(hexText: string, pageSize = 128): ParsedHexImage {
  if (!hexText || typeof hexText !== 'string') {
    throw new Error('HEX firmware image is empty.')
  }
  if (!Number.isInteger(pageSize) || pageSize <= 0 || pageSize % 2 !== 0) {
    throw new Error('Invalid AVR flash page size.')
  }

  const lines = hexText.split(/\r?\n/)
  const memory = new Map<number, number>()
  let upperBase = 0
  let sawEof = false

  for (let lineIndex = 0; lineIndex < lines.length; lineIndex += 1) {
    const line = lines[lineIndex].trim()
    if (!line) continue
    if (!line.startsWith(':')) {
      throw new Error(`Invalid Intel HEX line ${lineIndex + 1}: missing ':' start code.`)
    }
    const hex = line.slice(1)
    if (hex.length < 10 || hex.length % 2 !== 0 || !/^[0-9A-Fa-f]+$/.test(hex)) {
      throw new Error(`Malformed Intel HEX record at line ${lineIndex + 1}.`)
    }

    const rawBytes = new Uint8Array(hex.length / 2)
    let sum = 0
    for (let i = 0; i < rawBytes.length; i += 1) {
      const value = parseInt(hex.slice(i * 2, i * 2 + 2), 16)
      rawBytes[i] = value
      sum = (sum + value) & 0xff
    }
    if (sum !== 0) {
      throw new Error(`Intel HEX checksum mismatch at line ${lineIndex + 1}.`)
    }

    const byteCount = rawBytes[0]
    if (rawBytes.length !== byteCount + 5) {
      throw new Error(`Intel HEX length mismatch at line ${lineIndex + 1}.`)
    }
    const offset = (rawBytes[1] << 8) | rawBytes[2]
    const recordType = rawBytes[3]

    if (recordType === 0x00) {
      const baseAddr = upperBase + offset
      for (let i = 0; i < byteCount; i += 1) {
        memory.set(baseAddr + i, rawBytes[4 + i])
      }
    } else if (recordType === 0x01) {
      sawEof = true
      break
    } else if (recordType === 0x02) {
      if (byteCount !== 2) throw new Error(`Invalid type 02 record at line ${lineIndex + 1}.`)
      upperBase = ((rawBytes[4] << 8) | rawBytes[5]) << 4
    } else if (recordType === 0x04) {
      if (byteCount !== 2) throw new Error(`Invalid type 04 record at line ${lineIndex + 1}.`)
      upperBase = ((rawBytes[4] << 8) | rawBytes[5]) << 16
    } else if (recordType === 0x03 || recordType === 0x05) {
      // Entry point address records — ignored on AVR
    } else {
      throw new Error(`Unsupported Intel HEX record type 0x${recordType.toString(16)} at line ${lineIndex + 1}.`)
    }
  }

  if (!sawEof) {
    throw new Error('Intel HEX image is truncated (missing EOF :00000001FF record).')
  }
  if (memory.size === 0) {
    throw new Error('Intel HEX image contains zero program bytes.')
  }

  const pageMap = new Map<number, Uint8Array>()
  let highestAddress = 0
  for (const [addr, byte] of memory.entries()) {
    if (addr > highestAddress) highestAddress = addr
    const pageBase = Math.floor(addr / pageSize) * pageSize
    let page = pageMap.get(pageBase)
    if (!page) {
      page = new Uint8Array(pageSize)
      page.fill(0xff)
      pageMap.set(pageBase, page)
    }
    page[addr - pageBase] = byte
  }

  const pages: FlashPage[] = Array.from(pageMap.entries())
    .sort((a, b) => a[0] - b[0])
    .map(([byteAddress, data]) => ({ byteAddress, data }))

  return {
    totalBytes: memory.size,
    highestAddress,
    pages,
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, ms))
}

class BufferedSerialTransport {
  private reader: ReadableStreamDefaultReader<Uint8Array>
  private writer: WritableStreamDefaultWriter<Uint8Array>
  private queue: number[] = []
  private closed = false
  private waiters: Array<() => void> = []

  constructor(port: SerialPortLike) {
    if (!port.readable || !port.writable) {
      throw new Error('Selected serial port is not readable/writable.')
    }
    this.reader = port.readable.getReader()
    this.writer = port.writable.getWriter()
    void this.pump()
  }

  private notifyWaiters(): void {
    const pending = this.waiters.splice(0, this.waiters.length)
    for (const wake of pending) wake()
  }

  private async pump(): Promise<void> {
    try {
      while (!this.closed) {
        const { value, done } = await this.reader.read()
        if (done || this.closed) break
        if (value && value.length > 0) {
          for (let i = 0; i < value.length; i += 1) {
            this.queue.push(value[i])
          }
          this.notifyWaiters()
        }
      }
    } catch {
      // Stream cancelled or port closed
    } finally {
      this.notifyWaiters()
    }
  }

  private waitForData(timeoutMs: number): Promise<void> {
    if (this.queue.length > 0 || this.closed) return Promise.resolve()
    return new Promise(resolve => {
      let timer: ReturnType<typeof setTimeout> | null = null
      const wake = () => {
        if (timer) clearTimeout(timer)
        resolve()
      }
      timer = setTimeout(() => {
        const idx = this.waiters.indexOf(wake)
        if (idx !== -1) this.waiters.splice(idx, 1)
        resolve()
      }, timeoutMs)
      this.waiters.push(wake)
    })
  }

  async drainInput(waitMs = 20): Promise<void> {
    this.queue.length = 0
    await sleep(waitMs)
    this.queue.length = 0
  }

  async write(bytes: Uint8Array | number[]): Promise<void> {
    const payload = bytes instanceof Uint8Array ? bytes : Uint8Array.from(bytes)
    await this.writer.write(payload)
  }

  async readExact(length: number, timeoutMs = 800): Promise<Uint8Array> {
    const deadline = Date.now() + timeoutMs
    while (this.queue.length < length) {
      const remaining = deadline - Date.now()
      if (remaining <= 0 || this.closed) {
        throw new Error(`Bootloader response timed out (expected ${length} bytes, got ${this.queue.length}).`)
      }
      await this.waitForData(remaining)
    }
    return Uint8Array.from(this.queue.splice(0, length))
  }

  async readByte(timeoutMs = 800): Promise<number> {
    const out = await this.readExact(1, timeoutMs)
    return out[0]
  }

  async release(): Promise<void> {
    if (this.closed) return
    this.closed = true
    this.notifyWaiters()
    try {
      await this.reader.cancel()
    } catch { /* ignore */ }
    try {
      this.reader.releaseLock()
    } catch { /* ignore */ }
    try {
      this.writer.releaseLock()
    } catch { /* ignore */ }
  }
}

async function pulseBootloaderReset(port: SerialPortLike): Promise<void> {
  if (!port.setSignals) {
    await sleep(250)
    return
  }
  await port.setSignals({ dataTerminalReady: false, requestToSend: false })
  await sleep(60)
  await port.setSignals({ dataTerminalReady: true, requestToSend: true })
  await sleep(60)
  await port.setSignals({ dataTerminalReady: false, requestToSend: false })
  await sleep(220)
}

// ---------------------------------------------------------------------------
// STK500v1 Uploader (Optiboot / ATmegaBOOT — Arduino Uno & Nano)
// ---------------------------------------------------------------------------
const STK_OK = 0x10
const STK_INSYNC = 0x14
const CRC_EOP = 0x20
const STK_GET_SYNC = 0x30
const STK_ENTER_PROGMODE = 0x50
const STK_LEAVE_PROGMODE = 0x51
const STK_LOAD_ADDRESS = 0x55
const STK_PROG_PAGE = 0x64
const STK_READ_PAGE = 0x74
const STK_READ_SIGN = 0x75

async function stk500v1ExpectOk(io: BufferedSerialTransport, timeoutMs = 800): Promise<void> {
  const resp = await io.readExact(2, timeoutMs)
  if (resp[0] !== STK_INSYNC || resp[1] !== STK_OK) {
    throw new Error(`Unexpected STK500v1 status [0x${resp[0].toString(16)}, 0x${resp[1].toString(16)}].`)
  }
}

async function uploadStk500v1(
  io: BufferedSerialTransport,
  image: ParsedHexImage,
  profile: AvrBoardProfile,
  baudRate: number,
  onProgress?: (p: FlashProgress) => void,
): Promise<void> {
  onProgress?.({ stage: 'syncing', percent: 10, baudRate, message: `Syncing with Optiboot @ ${baudRate} baud…` })

  let synced = false
  for (let attempt = 0; attempt < 12; attempt += 1) {
    await io.drainInput(20)
    await io.write([STK_GET_SYNC, CRC_EOP])
    try {
      await stk500v1ExpectOk(io, 220)
      synced = true
      break
    } catch {
      await sleep(45)
    }
  }
  if (!synced) {
    throw new Error(`Could not sync with ${profile.name} bootloader at ${baudRate} baud.`)
  }

  await io.write([STK_ENTER_PROGMODE, CRC_EOP])
  await stk500v1ExpectOk(io, 600)

  // Read MCU signature to confirm valid target
  await io.write([STK_READ_SIGN, CRC_EOP])
  const sigResp = await io.readExact(5, 600)
  if (sigResp[0] !== STK_INSYNC || sigResp[4] !== STK_OK) {
    throw new Error('Failed to read AVR device signature.')
  }

  const totalPages = image.pages.length
  for (let idx = 0; idx < totalPages; idx += 1) {
    const page = image.pages[idx]
    const wordAddr = page.byteAddress >>> 1
    await io.write([STK_LOAD_ADDRESS, wordAddr & 0xff, (wordAddr >>> 8) & 0xff, CRC_EOP])
    await stk500v1ExpectOk(io, 600)

    const len = page.data.length
    const packet = new Uint8Array(5 + len)
    packet[0] = STK_PROG_PAGE
    packet[1] = (len >>> 8) & 0xff
    packet[2] = len & 0xff
    packet[3] = 0x46 // 'F' Flash memory
    packet.set(page.data, 4)
    packet[4 + len] = CRC_EOP

    await io.write(packet)
    await stk500v1ExpectOk(io, 1500)

    const pct = 15 + Math.round(((idx + 1) / totalPages) * 72)
    onProgress?.({
      stage: 'writing',
      percent: pct,
      baudRate,
      pagesWritten: idx + 1,
      totalPages,
      message: `Writing flash page ${idx + 1}/${totalPages} (${image.totalBytes} bytes)…`,
    })
  }

  // Spot-verify first and last page
  onProgress?.({ stage: 'verifying', percent: 92, baudRate, message: 'Verifying written flash memory…' })
  const verifyIndices = totalPages > 1 ? [0, totalPages - 1] : [0]
  for (const idx of verifyIndices) {
    const page = image.pages[idx]
    const wordAddr = page.byteAddress >>> 1
    await io.write([STK_LOAD_ADDRESS, wordAddr & 0xff, (wordAddr >>> 8) & 0xff, CRC_EOP])
    await stk500v1ExpectOk(io, 600)

    const len = page.data.length
    await io.write([STK_READ_PAGE, (len >>> 8) & 0xff, len & 0xff, 0x46, CRC_EOP])
    const readBack = await io.readExact(len + 2, 1200)
    if (readBack[0] !== STK_INSYNC || readBack[len + 1] !== STK_OK) {
      throw new Error('Flash readback framing error during verification.')
    }
    for (let b = 0; b < len; b += 1) {
      if (readBack[1 + b] !== page.data[b]) {
        throw new Error(`Flash verification mismatch at byte 0x${(page.byteAddress + b).toString(16)}.`)
      }
    }
  }

  await io.write([STK_LEAVE_PROGMODE, CRC_EOP])
  await stk500v1ExpectOk(io, 600)
}

// ---------------------------------------------------------------------------
// STK500v2 Uploader (Arduino Mega 2560 — stk500boot_v2)
// ---------------------------------------------------------------------------
const V2_MESSAGE_START = 0x1b
const V2_TOKEN = 0x0e
const V2_STATUS_CMD_OK = 0x00
const V2_CMD_SIGN_ON = 0x01
const V2_CMD_LOAD_ADDRESS = 0x06
const V2_CMD_ENTER_PROGMODE_ISP = 0x10
const V2_CMD_LEAVE_PROGMODE_ISP = 0x11
const V2_CMD_PROGRAM_FLASH_ISP = 0x13

export function encodeStk500v2Frame(seq: number, body: Uint8Array | number[]): Uint8Array {
  const payload = body instanceof Uint8Array ? body : Uint8Array.from(body)
  const frame = new Uint8Array(5 + payload.length + 1)
  frame[0] = V2_MESSAGE_START
  frame[1] = seq & 0xff
  frame[2] = (payload.length >>> 8) & 0xff
  frame[3] = payload.length & 0xff
  frame[4] = V2_TOKEN
  frame.set(payload, 5)
  let xor = 0
  for (let i = 0; i < frame.length - 1; i += 1) {
    xor ^= frame[i]
  }
  frame[frame.length - 1] = xor
  return frame
}

async function stk500v2Transact(
  io: BufferedSerialTransport,
  seq: number,
  body: Uint8Array | number[],
  timeoutMs = 1200,
): Promise<Uint8Array> {
  await io.write(encodeStk500v2Frame(seq, body))
  const startDeadline = Date.now() + timeoutMs
  let startByte = 0
  while (Date.now() < startDeadline) {
    startByte = await io.readByte(Math.max(40, startDeadline - Date.now()))
    if (startByte === V2_MESSAGE_START) break
  }
  if (startByte !== V2_MESSAGE_START) {
    throw new Error('STK500v2 frame header not received.')
  }
  const header = await io.readExact(4, timeoutMs)
  const rxSeq = header[0]
  const msgLen = (header[1] << 8) | header[2]
  const token = header[3]
  if (token !== V2_TOKEN) {
    throw new Error('Invalid STK500v2 frame token.')
  }
  const payloadAndCrc = await io.readExact(msgLen + 1, timeoutMs)
  let xor = V2_MESSAGE_START ^ header[0] ^ header[1] ^ header[2] ^ header[3]
  for (let i = 0; i < msgLen; i += 1) {
    xor ^= payloadAndCrc[i]
  }
  if (xor !== payloadAndCrc[msgLen]) {
    throw new Error('STK500v2 frame checksum mismatch.')
  }
  if (rxSeq !== (seq & 0xff)) {
    throw new Error('STK500v2 sequence number mismatch.')
  }
  const response = payloadAndCrc.slice(0, msgLen)
  if (response.length < 2 || response[1] !== V2_STATUS_CMD_OK) {
    throw new Error(`STK500v2 command 0x${response[0]?.toString(16)} failed.`)
  }
  return response
}

async function uploadStk500v2(
  io: BufferedSerialTransport,
  image: ParsedHexImage,
  profile: AvrBoardProfile,
  baudRate: number,
  onProgress?: (p: FlashProgress) => void,
): Promise<void> {
  onProgress?.({ stage: 'syncing', percent: 10, baudRate, message: `Syncing with Mega 2560 STK500v2 @ ${baudRate} baud…` })
  let seq = 1
  let synced = false
  for (let attempt = 0; attempt < 10; attempt += 1) {
    await io.drainInput(25)
    try {
      await stk500v2Transact(io, seq++, [V2_CMD_SIGN_ON], 280)
      synced = true
      break
    } catch {
      await sleep(50)
    }
  }
  if (!synced) {
    throw new Error(`Could not sync with ${profile.name} bootloader at ${baudRate} baud.`)
  }

  await stk500v2Transact(
    io,
    seq++,
    [V2_CMD_ENTER_PROGMODE_ISP, 0xc8, 0x64, 0x19, 0x20, 0x00, 0x53, 0x03, 0xac, 0x53, 0x00, 0x00],
    800,
  )

  const totalPages = image.pages.length
  for (let idx = 0; idx < totalPages; idx += 1) {
    const page = image.pages[idx]
    const wordAddr = ((page.byteAddress >>> 1) | 0x80000000) >>> 0
    await stk500v2Transact(
      io,
      seq++,
      [
        V2_CMD_LOAD_ADDRESS,
        (wordAddr >>> 24) & 0xff,
        (wordAddr >>> 16) & 0xff,
        (wordAddr >>> 8) & 0xff,
        wordAddr & 0xff,
      ],
      800,
    )

    const len = page.data.length
    const cmd = new Uint8Array(10 + len)
    cmd[0] = V2_CMD_PROGRAM_FLASH_ISP
    cmd[1] = (len >>> 8) & 0xff
    cmd[2] = len & 0xff
    cmd[3] = 0xc1
    cmd[4] = 0x0a
    cmd[5] = 0x40
    cmd[6] = 0x4c
    cmd[7] = 0x20
    cmd[8] = 0x00
    cmd[9] = 0x00
    cmd.set(page.data, 10)
    await stk500v2Transact(io, seq++, cmd, 2000)

    const pct = 15 + Math.round(((idx + 1) / totalPages) * 80)
    onProgress?.({
      stage: 'writing',
      percent: pct,
      baudRate,
      pagesWritten: idx + 1,
      totalPages,
      message: `Writing Mega flash page ${idx + 1}/${totalPages} (${image.totalBytes} bytes)…`,
    })
  }

  await stk500v2Transact(io, seq++, [V2_CMD_LEAVE_PROGMODE_ISP, 0x01, 0x01], 800)
}

/**
 * Flash compiled Intel HEX firmware onto a physical AVR Arduino board over browser WebSerial.
 */
export async function flashAvrOverWebSerial(options: {
  board: string
  hex: string
  port?: SerialPortLike
  onProgress?: (progress: FlashProgress) => void
}): Promise<{ board: string; baudRate: number; bytesWritten: number; pagesWritten: number; portLabel: string }> {
  const profile = AVR_FLASH_PROFILES[options.board]
  if (!profile) {
    throw new Error(
      `Direct browser WebSerial flashing supports Arduino Uno, Nano, and Mega 2560 (got ${options.board}). Download the compiled binary or use arduino-cli for this target.`,
    )
  }

  const image = parseIntelHex(options.hex, profile.pageSize)
  if (image.highestAddress >= profile.maxFlashBytes) {
    throw new Error(
      `Compiled firmware (${image.highestAddress + 1} bytes) exceeds ${profile.name} flash limit (${profile.maxFlashBytes} bytes).`,
    )
  }

  const port = options.port ?? (await requestBrowserSerialPort())
  const portLabel = formatUsbPortInfo(port)
  let lastError: Error | null = null

  for (const baudRate of profile.baudRates) {
    options.onProgress?.({
      stage: 'opening',
      percent: 4,
      baudRate,
      message: `Opening ${portLabel} @ ${baudRate} baud…`,
    })
    let io: BufferedSerialTransport | null = null
    try {
      await port.open({ baudRate })
      options.onProgress?.({
        stage: 'resetting',
        percent: 7,
        baudRate,
        message: 'Pulsing DTR/RTS to enter bootloader…',
      })
      await pulseBootloaderReset(port)
      io = new BufferedSerialTransport(port)

      if (profile.protocol === 'stk500v1') {
        await uploadStk500v1(io, image, profile, baudRate, options.onProgress)
      } else {
        await uploadStk500v2(io, image, profile, baudRate, options.onProgress)
      }

      await io.release()
      io = null
      await port.close()

      options.onProgress?.({
        stage: 'done',
        percent: 100,
        baudRate,
        pagesWritten: image.pages.length,
        totalPages: image.pages.length,
        message: `Flashed ${image.totalBytes} bytes (${image.pages.length} pages) to ${portLabel} @ ${baudRate} baud!`,
      })
      return {
        board: profile.id,
        baudRate,
        bytesWritten: image.totalBytes,
        pagesWritten: image.pages.length,
        portLabel,
      }
    } catch (err) {
      lastError = err instanceof Error ? err : new Error(String(err))
      if (io) await io.release()
      try {
        await port.close()
      } catch { /* ignore */ }
      await sleep(140)
    }
  }

  throw lastError ?? new Error('USB flash failed. Check cable, select the right board, and close any other Serial Monitor.')
}
