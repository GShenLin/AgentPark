export function isCloudPortal(): boolean {
  return typeof document !== 'undefined' && document.querySelector('meta[name="agentpark-portal"]') !== null
}

export function isPeerBoard(): boolean {
  return typeof window !== 'undefined' && /^\/peer-board\/[a-f0-9]{64}$/.test(window.location?.pathname)
}

export function isRemoteBoard(): boolean {
  return isPeerBoard() || (isCloudPortal() && /^\/board\/[a-f0-9]{64}$/.test(window.location.pathname))
}
