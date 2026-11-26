import { useEffect, useRef, useState } from 'react'
import { Wifi, X } from 'lucide-react'
import { getEspBridgeStatus, getEspNetwork, getEspNetworkSnapshot, setEspBridgeEnabled, setEspNetwork, subscribeEspBridgeStatus, subscribeEspNetwork } from '../../hardware/espNetwork'
import type { EspBridgeStatus, EspNetworkSnapshot } from '../../hardware/espNetwork'
import type { EspWifiAuth, EspWifiSaePwe } from '../../hardware/espNetwork'
import { disconnectEspBridge, ensureEspBridgeRelay, refreshEspBridgeRelayStatus } from '../../hardware/espNetworkBridge'

const AUTH_LABELS: Record<EspWifiAuth, string> = {
  'wpa2-wpa3': 'WPA2 / WPA3 transition',
  'wpa3-sae': 'WPA3 SAE',
  'wpa2-psk': 'WPA2-PSK',
  open: 'Open network',
}

export function EspNetworkDialog({ projectId, board, running, onClose }: { projectId: string; board: string; running: boolean; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [settings, setSettings] = useState(() => getEspNetwork(projectId))
  const [error, setError] = useState('')
  const [saved, setSaved] = useState(false)
  const [traffic, setTraffic] = useState<EspNetworkSnapshot>(() => getEspNetworkSnapshot(projectId))
  const [bridge, setBridge] = useState<EspBridgeStatus>(() => getEspBridgeStatus(projectId))
  const supported = board === 'esp32-c3' || board === 'esp32-s3'
  const wpa3 = settings.auth === 'wpa2-wpa3' || settings.auth === 'wpa3-sae'

  useEffect(() => { dialog.current?.showModal(); return () => dialog.current?.close() }, [])
  useEffect(() => {
    setSettings(getEspNetwork(projectId))
    setTraffic(getEspNetworkSnapshot(projectId))
    setError('')
    setSaved(false)
    if (supported) void ensureEspBridgeRelay(projectId).catch(() => {})
    else void refreshEspBridgeRelayStatus(projectId).catch(() => {})
    return subscribeEspNetwork(projectId, setTraffic)
  }, [projectId, supported])
  useEffect(() => subscribeEspBridgeStatus(projectId, setBridge), [projectId])

  const update = (patch: Partial<typeof settings>) => {
    setSettings(current => ({ ...current, ...patch }))
    setError('')
    setSaved(false)
  }

  const updateBridge = (enabled: boolean) => {
    setEspBridgeEnabled(projectId, enabled)
    if (!enabled) {
      disconnectEspBridge(projectId)
      return
    }
    void ensureEspBridgeRelay(projectId).catch((reason: unknown) => {
      setError(reason instanceof Error ? reason.message : 'Could not connect the local Wi-Fi bridge.')
    })
  }

  return <dialog ref={dialog} className="hw-board-flash" aria-label="Simulated Wi-Fi network" onCancel={onClose}>
    <header><strong><Wifi size={17}/>Simulated Wi-Fi</strong><button aria-label="Close simulated Wi-Fi" onClick={onClose}><X size={16}/></button></header>
    <p>Configure the access point provided by the browser ESP emulator. Firmware should use these same credentials.</p>
    {!supported && <p role="status">This board does not have a supported browser Wi-Fi emulator. Circuit and source editing remain available.</p>}
    <label>Network name (SSID)
      <input aria-label="Simulated network SSID" value={settings.ssid} maxLength={32} disabled={!supported || running} onChange={event => update({ ssid: event.target.value })}/>
    </label>
    <label>Security
      <select aria-label="Simulated Wi-Fi security" value={settings.auth} disabled={!supported || running} onChange={event => {
        const auth = event.target.value as EspWifiAuth
        update({ auth, ...(auth === 'open' ? { password: '' } : {}) })
      }}>
        {Object.entries(AUTH_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select>
    </label>
    <label>Passphrase
      <input aria-label="Simulated network password" type="password" autoComplete="new-password" value={settings.password} disabled={!supported || running || settings.auth === 'open'} onChange={event => update({ password: event.target.value })}/>
    </label>
    {wpa3 && <label>WPA3 SAE password-element mode
      <select aria-label="WPA3 SAE mode" value={settings.saePwe} disabled={!supported || running} onChange={event => update({ saePwe: event.target.value as EspWifiSaePwe })}>
        <option value="both">H2E and hunt-and-peck</option>
        <option value="h2e">H2E only</option>
        <option value="hunt-and-peck">Hunt-and-peck only</option>
      </select>
    </label>}
    <p>Credentials stay in page memory and are not saved with the project or sent to the AI. The emulator associates with this simulated AP; enable the host bridge below to give guest Ethernet frames real DHCP, DNS and NAT.</p>
    <section className="esp-wifi-bridge" aria-label="Host network bridge">
      <strong>Host network bridge</strong>
      <label className="esp-bridge-toggle">
        <input type="checkbox" checked={bridge.enabled} disabled={!supported || running} onChange={event => updateBridge(event.target.checked)}/>
        Relay guest Wi-Fi to the host network
      </label>
      <p>Relay {bridge.relay}; link {bridge.link}. {bridge.message || 'WireUp starts the local bridge automatically for real HTTPS API calls.'}</p>
      <p>Uses a local TAP with slirp4netns NAT — no sudo prompt and no fabricated API responses; TLS terminates at the real server.</p>
    </section>
    <section className="esp-wifi-activity" aria-label="Wi-Fi packet activity">
      <strong>Packet activity</strong>
      <p>TX {traffic.txPackets} · RX {traffic.rxPackets} · dropped batches {traffic.droppedPackets}</p>
      {traffic.recentPackets.length > 0 && <ol aria-label="Wi-Fi packet log">
        {traffic.recentPackets.map((packet, index) => <li key={`${packet.timestamp}-${index}`}>
          <time>{new Date(packet.timestamp).toLocaleTimeString()}</time>{' '}
          <span>{packet.direction.toUpperCase()} {packet.protocol}</span>{' '}
          <span>{packet.source ?? '—'} → {packet.destination ?? '—'}</span>{' '}
          <span>{packet.bytes} B</span>
        </li>)}
      </ol>}
      {traffic.recentPackets.length === 0 && <p>No guest Ethernet frames observed this run.</p>}
    </section>
    {running && <p role="status">Stop simulation before changing network settings.</p>}
    {error && <p role="alert">{error}</p>}
    {saved && <p role="status">Saved. Settings apply the next time simulation starts.</p>}
    <footer><button disabled={!supported || running} onClick={() => {
      try { setSettings(setEspNetwork(projectId, settings)); setSaved(true); setError('') }
      catch (err) { setError(err instanceof Error ? err.message : 'Invalid network settings.') }
    }}>Apply network settings</button></footer>
  </dialog>
}
