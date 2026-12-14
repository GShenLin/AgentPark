import type { InjectionKey, Ref } from 'vue'

export const cloudBoardControls: InjectionKey<{
  ready: Readonly<Ref<boolean>>
  status: Readonly<Ref<string>>
  error: Readonly<Ref<string>>
  boundDeviceId: Readonly<Ref<string | null>>
  openDevicePicker: () => void
  reconnect: () => Promise<void>
  logout: () => Promise<void>
  logoutAccount: () => Promise<void>
}> = Symbol('cloud-board-controls')
