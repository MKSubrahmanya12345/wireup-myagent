export type EspWifiDirection = 'tx' | 'rx'
export type EspWifiPacketSummary = {
  direction: EspWifiDirection
  protocol: string
  source: string | null
  destination: string | null
  bytes: number
  timestamp: number
}

type Prefix = { size: 2 | 4; littleEndian: boolean }
const PREFIXES: Prefix[] = [
  { size: 4, littleEndian: true },
  { size: 2, littleEndian: true },
  { size: 4, littleEndian: false },
  { size: 2, littleEndian: false },
]
const MAX_FRAME_BYTES = 9216
const MAX_BATCH_BYTES = 256 * 1024
const MAX_FRAMES = 128
const MIN_ETHERTYPE = 0x0600

function uint(view: DataView, offset: number, size: 2 | 4, littleEndian: boolean): number {
  return size === 2 ? view.getUint16(offset, littleEndian) : view.getUint32(offset, littleEndian)
}

function splitWithPrefix(batch: Uint8Array, prefix: Prefix): Uint8Array[] | null {
  const view = new DataView(batch.buffer, batch.byteOffset, batch.byteLength)
  const frames: Uint8Array[] = []
  let offset = 0
  while (offset < batch.length) {
    if (frames.length >= MAX_FRAMES || offset + prefix.size > batch.length) return null
    const length = uint(view, offset, prefix.size, prefix.littleEndian)
    offset += prefix.size
    if (length < 14 || length > MAX_FRAME_BYTES || offset + length > batch.length) return null
    const frame = batch.subarray(offset, offset + length)
    const frameView = new DataView(frame.buffer, frame.byteOffset, frame.byteLength)
    if (frameView.getUint16(12, false) < MIN_ETHERTYPE) return null
    frames.push(frame.slice())
    offset += length
  }
  return frames.length ? frames : null
}

/** Decode the ESP-EMU length-prefixed Ethernet TX queue without exposing packet payloads. */
export function splitEspWifiTxBatch(batch: Uint8Array): Uint8Array[] {
  if (!(batch instanceof Uint8Array)) throw new Error('ESP Wi-Fi TX batch must be a byte array.')
  if (!batch.length) return []
  if (batch.length > MAX_BATCH_BYTES) throw new Error('ESP Wi-Fi TX batch exceeded the safe 256 KiB limit.')
  for (const prefix of PREFIXES) {
    const frames = splitWithPrefix(batch, prefix)
    if (frames) return frames
  }
  throw new Error('ESP Wi-Fi TX batch has an invalid length prefix or Ethernet frame.')
}

function mac(bytes: Uint8Array, offset: number): string {
  return Array.from(bytes.subarray(offset, offset + 6), byte => byte.toString(16).padStart(2, '0')).join(':')
}

function ipv4(bytes: Uint8Array, offset: number): string {
  return `${bytes[offset]}.${bytes[offset + 1]}.${bytes[offset + 2]}.${bytes[offset + 3]}`
}

function ipv6(bytes: Uint8Array, offset: number): string {
  const words: string[] = []
  for (let i = 0; i < 16; i += 2) words.push(((bytes[offset + i] << 8) | bytes[offset + i + 1]).toString(16))
  return words.join(':')
}

function transport(frame: Uint8Array, offset: number, protocol: number): string {
  if (protocol === 1) return 'ICMP'
  if (protocol === 58) return 'ICMPv6'
  if ((protocol === 6 || protocol === 17) && frame.length >= offset + 4) {
    const view = new DataView(frame.buffer, frame.byteOffset, frame.byteLength)
    const name = protocol === 6 ? 'TCP' : 'UDP'
    return `${name} ${view.getUint16(offset, false)}→${view.getUint16(offset + 2, false)}`
  }
  return `IP protocol ${protocol}`
}

/** Produce a bounded, payload-free display summary for the workspace packet panel. */
export function summarizeEspEthernetFrame(frame: Uint8Array, direction: EspWifiDirection, timestamp = Date.now()): EspWifiPacketSummary {
  if (!(frame instanceof Uint8Array) || frame.length < 14 || frame.length > MAX_FRAME_BYTES) throw new Error('Invalid ESP Ethernet frame size.')
  const view = new DataView(frame.buffer, frame.byteOffset, frame.byteLength)
  const etherType = view.getUint16(12, false)
  const summary: EspWifiPacketSummary = {
    direction,
    protocol: `EtherType 0x${etherType.toString(16).padStart(4, '0')}`,
    source: mac(frame, 6), destination: mac(frame, 0), bytes: frame.length, timestamp,
  }
  if (etherType === 0x0806) summary.protocol = 'ARP'
  else if (etherType === 0x0800 && frame.length >= 34) {
    const ipOffset = 14
    const ihl = (frame[ipOffset] & 0x0f) * 4
    if ((frame[ipOffset] >>> 4) !== 4 || ihl < 20 || frame.length < ipOffset + ihl) return summary
    summary.source = ipv4(frame, ipOffset + 12)
    summary.destination = ipv4(frame, ipOffset + 16)
    summary.protocol = transport(frame, ipOffset + ihl, frame[ipOffset + 9])
  } else if (etherType === 0x86dd && frame.length >= 54 && (frame[14] >>> 4) === 6) {
    summary.source = ipv6(frame, 22)
    summary.destination = ipv6(frame, 38)
    summary.protocol = transport(frame, 54, frame[20])
  } else if (etherType === 0x888e) summary.protocol = 'EAPOL'
  else if (etherType === 0x8100 || etherType === 0x88a8) summary.protocol = 'VLAN'
  return summary
}
