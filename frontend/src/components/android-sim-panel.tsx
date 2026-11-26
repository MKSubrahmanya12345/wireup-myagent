import { useCallback, useEffect, useRef, useState } from 'react'
import { Smartphone } from 'lucide-react'

const STATUS_INTERVAL = 5000
const PING_INTERVAL = 10000
const RETRY_INTERVAL = 2000

type BridgeStatus = {
  appliance: string
  boot_completed: boolean
  name: string
  package: string
  controlMode: string
  ready: boolean
}

type SignalData = {
  type?: string
  sdp?: string
  candidate?: string
  sdpMid?: string | null
  sdpMLineIndex?: number | null
}

type SessionMessage = {
  type: string
  state?: string
  reason?: string
  boot_completed?: boolean
  iceServers?: RTCIceServer[]
  iceTransportPolicy?: string
  data?: SignalData
}

/** Passive Android appliance view; game input comes from the ESP32 joystick UART channel. */
export function AndroidSimPanel() {
  const [status, setStatus] = useState<BridgeStatus | null>(null)
  const [statusError, setStatusError] = useState('')
  const [streamError, setStreamError] = useState('')
  const [streamState, setStreamState] = useState<'connecting' | 'starting' | 'negotiating' | 'live' | 'retrying'>('connecting')
  const mounted = useRef(true)
  const closing = useRef(false)
  const videoRef = useRef<HTMLVideoElement>(null)
  const socketRef = useRef<WebSocket | null>(null)
  const peerRef = useRef<RTCPeerConnection | null>(null)
  const queueRef = useRef<Promise<void>>(Promise.resolve())
  const candidatesRef = useRef<RTCIceCandidateInit[]>([])
  const retryRef = useRef<number | undefined>(undefined)
  const pingRef = useRef<number | undefined>(undefined)

  const loadStatus = useCallback(async () => {
    try {
      const response = await fetch('/api/android-bridge/status', { cache: 'no-store' })
      const data = await response.json() as BridgeStatus & { error?: string }
      if (!response.ok) throw new Error(data.error || `Android bridge returned ${response.status}`)
      if (mounted.current) {
        setStatus(data)
        setStatusError('')
      }
    } catch (reason) {
      if (mounted.current) setStatusError(reason instanceof Error ? reason.message : 'Unable to read the Android appliance.')
    }
  }, [])

  const send = useCallback((message: object) => {
    const socket = socketRef.current
    if (!socket || socket.readyState !== WebSocket.OPEN) return false
    socket.send(JSON.stringify(message))
    return true
  }, [])

  const signal = useCallback((data: SignalData) => { send({ type: 'jsep', data }) }, [send])

  const closePeer = useCallback(() => {
    const peer = peerRef.current
    peerRef.current = null
    candidatesRef.current = []
    queueRef.current = Promise.resolve()
    if (videoRef.current) videoRef.current.srcObject = null
    peer?.close()
  }, [])

  const startStream = useCallback(() => {
    if (!mounted.current || closing.current) return
    setStreamState('starting')
    setStreamError('')
    send({ type: 'stream', action: 'start' })
  }, [send])

  const scheduleStart = useCallback((reason = '') => {
    if (!mounted.current || closing.current) return
    if (/not_running|android is not running/i.test(reason)) void loadStatus()
    window.clearTimeout(retryRef.current)
    setStreamState('retrying')
    retryRef.current = window.setTimeout(startStream, RETRY_INTERVAL)
  }, [loadStatus, startStream])

  const createPeer = useCallback((config: { iceServers?: RTCIceServer[]; iceTransportPolicy?: string }) => {
    closePeer()
    const peer = new RTCPeerConnection({
      iceServers: config.iceServers ?? [],
      iceTransportPolicy: (config.iceTransportPolicy as RTCIceTransportPolicy | undefined) ?? 'relay',
    })
    peerRef.current = peer
    peer.addEventListener('track', ({ track, receiver }) => {
      if (peerRef.current !== peer || track.kind !== 'video') return
      // Show frames as they arrive; no extra jitter buffer.
      const lowLatency = receiver as unknown as { jitterBufferTarget?: number; playoutDelayHint?: number }
      if ('jitterBufferTarget' in lowLatency) lowLatency.jitterBufferTarget = 0
      else if ('playoutDelayHint' in lowLatency) lowLatency.playoutDelayHint = 0
      if (videoRef.current) {
        videoRef.current.srcObject = new MediaStream([track])
        void videoRef.current.play().catch(() => {})
      }
      setStreamState('live')
      setStreamError('')
    })
    peer.addEventListener('icecandidate', ({ candidate }) => {
      if (peerRef.current !== peer || !candidate?.candidate) return
      signal({
        candidate: candidate.candidate,
        sdpMid: candidate.sdpMid,
        sdpMLineIndex: candidate.sdpMLineIndex,
      })
    })
    const failed = () => {
      if (peerRef.current === peer) scheduleStart('video connection failed')
    }
    peer.addEventListener('iceconnectionstatechange', () => {
      if (peer.iceConnectionState === 'failed') failed()
    })
    peer.addEventListener('connectionstatechange', () => {
      if (peer.connectionState === 'failed') failed()
    })
  }, [closePeer, signal, scheduleStart])

  const applySignal = useCallback((data: SignalData) => {
    const peer = peerRef.current
    if (!peer) return
    queueRef.current = queueRef.current.then(async () => {
      if (peerRef.current !== peer) return
      if (data.type === 'offer' && typeof data.sdp === 'string') {
        await peer.setRemoteDescription({ type: 'offer', sdp: data.sdp })
        for (const candidate of candidatesRef.current.splice(0)) {
          await peer.addIceCandidate(candidate).catch(() => {})
        }
        const answer = await peer.createAnswer()
        await peer.setLocalDescription(answer)
        signal({ type: 'answer', sdp: peer.localDescription?.sdp || answer.sdp || '' })
      } else if (typeof data.candidate === 'string') {
        const candidate: RTCIceCandidateInit = {
          candidate: data.candidate,
          sdpMid: data.sdpMid ?? undefined,
          sdpMLineIndex: typeof data.sdpMLineIndex === 'number' ? data.sdpMLineIndex : undefined,
        }
        if (peer.remoteDescription) await peer.addIceCandidate(candidate).catch(() => {})
        else candidatesRef.current.push(candidate)
      }
    }).catch(() => {})
  }, [signal])

  useEffect(() => {
    mounted.current = true
    closing.current = false
    void loadStatus()
    let socket: WebSocket | null = null

    const connect = () => {
      if (!mounted.current || closing.current) return
      window.clearTimeout(retryRef.current)
      window.clearInterval(pingRef.current)
      const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
      socket = new WebSocket(`${protocol}//${location.host}/android-bridge/session`)
      socketRef.current = socket
      socket.addEventListener('open', () => {
        if (!mounted.current || closing.current) return
        setStreamError('')
        pingRef.current = window.setInterval(() => { send({ type: 'ping' }) }, PING_INTERVAL)
        startStream()
      })
      socket.addEventListener('message', (event) => {
        if (!mounted.current || closing.current) return
        let message: SessionMessage
        try {
          message = JSON.parse(String(event.data)) as SessionMessage
        } catch {
          return
        }
        if (message.type === 'status') {
          setStatus(previous => ({
            appliance: message.state ?? previous?.appliance ?? 'unknown',
            boot_completed: message.boot_completed ?? previous?.boot_completed ?? false,
            name: previous?.name ?? 'Android sim',
            package: previous?.package ?? '',
            controlMode: previous?.controlMode ?? 'swipes',
            ready: (message.state === 'running' && Boolean(message.boot_completed)) || Boolean(previous?.ready),
          }))
          return
        }
        if (message.type === 'stream') {
          if (message.state === 'starting') setStreamState('starting')
          else if (message.state === 'configured') {
            createPeer({ iceServers: message.iceServers, iceTransportPolicy: message.iceTransportPolicy })
            setStreamState('negotiating')
          } else if (message.state === 'ended') {
            closePeer()
            const reason = message.reason || 'Android stream ended.'
            setStreamError(reason)
            scheduleStart(reason)
          }
          return
        }
        if (message.type === 'jsep' && message.data) applySignal(message.data)
      })
      socket.addEventListener('close', () => {
        if (!mounted.current || closing.current) return
        window.clearInterval(pingRef.current)
        socketRef.current = null
        closePeer()
        setStreamState('retrying')
        setStreamError('Android signaling disconnected. Reconnecting…')
        retryRef.current = window.setTimeout(connect, RETRY_INTERVAL)
      })
      socket.addEventListener('error', () => {
        if (mounted.current && !closing.current) setStreamError('Android signaling relay failed. Reconnecting…')
      })
    }

    connect()
    const statusTimer = window.setInterval(() => { void loadStatus() }, STATUS_INTERVAL)
    return () => {
      mounted.current = false
      closing.current = true
      window.clearInterval(statusTimer)
      window.clearInterval(pingRef.current)
      window.clearTimeout(retryRef.current)
      if (socket) {
        try {
          if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: 'stream', action: 'stop' }))
        } catch {
          // The socket may already be closing.
        }
        socket.close()
      }
      socketRef.current = null
      closePeer()
    }
  }, [applySignal, closePeer, createPeer, loadStatus, scheduleStart, send, startStream])

  const ready = Boolean(status?.ready && status.appliance === 'running' && status.boot_completed)
  const error = statusError || streamError

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden bg-[#121316] text-[#d5d8de]">
      <div className="flex min-h-[37px] items-center gap-2 border-b border-[#28292e] px-3 text-[10px]">
        <Smartphone size={13} className="shrink-0 text-[#7fa8dc]" />
        <span className="truncate font-medium">{status?.name ?? 'Android sim'}</span>
        <span className={`ml-auto flex shrink-0 items-center gap-1 ${ready ? 'text-[#7fd6a1]' : 'text-[#8f929a]'}`}>
          <i className={`h-1.5 w-1.5 rounded-full ${ready ? 'bg-[#7fd6a1]' : 'bg-[#777b85]'}`} />
          {status?.appliance ?? 'checking…'}
        </span>
      </div>

      {error && <p role="alert" className="mx-3 mt-2 rounded border border-[#5b3333] bg-[#2a191b] px-2 py-1.5 text-[9px] leading-relaxed text-[#f0a9a9]">{error}</p>}

      <div className="relative flex min-h-0 flex-1 items-center justify-center bg-[#0d0e10] p-3">
        <video
          ref={videoRef}
          aria-label="Android appliance live screen"
          autoPlay
          playsInline
          muted
          className={`max-h-full max-w-full rounded-md border border-[#2c2e33] object-contain shadow-[0_10px_40px_#0008] ${streamState === 'live' ? '' : 'opacity-0'}`}
        />
        {streamState !== 'live' && (
          <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center text-center text-[10px] leading-relaxed text-[#8f929a]">
            <Smartphone size={26} className="mb-2 text-[#4d525c]" />
            {streamState === 'retrying' ? 'Reconnecting to Android display…' : 'Starting Android live display…'}
            <br />
            <span className="text-[9px]">state: {streamState}</span>
          </div>
        )}
      </div>

      <div className="border-t border-[#28292e] px-3 py-2 text-[9px] leading-relaxed text-[#8f929a]">
        Controlled by the ESP32 joystick · UART → phone bridge
        {status?.controlMode ? ` · phone mode: ${status.controlMode}` : ''}
      </div>
    </div>
  )
}
