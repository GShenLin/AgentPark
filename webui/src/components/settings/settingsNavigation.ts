import { inject, onBeforeUnmount, onMounted, ref, type InjectionKey, type Ref } from 'vue'

type DetailBack = (compact: boolean) => boolean

export interface SettingsNavigation {
  compact: Ref<boolean>
  detailBack: Ref<DetailBack | null>
}

export const settingsNavigationKey: InjectionKey<SettingsNavigation> = Symbol('settings-navigation')

export function createSettingsPageNavigation(options: {
  compact: Ref<boolean>
  busy: Ref<boolean>
  hasChanges: Ref<boolean>
  confirmDiscard: () => boolean
  exit: () => void
  sectionOnly?: boolean
}) {
  const sectionOpen = ref(!!options.sectionOnly)
  const detailBack = ref<DetailBack | null>(null)
  const confirmLeave = () => !options.busy.value
    && (!options.hasChanges.value || options.confirmDiscard())
  const handleBack = () => {
    if (options.busy.value) return
    const compact = options.compact.value
    if ((!compact || sectionOpen.value) && detailBack.value?.(compact)) return
    if (compact && sectionOpen.value && !options.sectionOnly) {
      sectionOpen.value = false
      return
    }
    if (confirmLeave()) options.exit()
  }
  return { sectionOpen, detailBack, confirmLeave, handleBack }
}

export function useCompactSettings() {
  const compact = ref(false)
  let media: MediaQueryList | undefined
  const update = () => { compact.value = Boolean(media?.matches) }
  onMounted(() => {
    media = window.matchMedia('(max-width: 960px)')
    update()
    media.addEventListener('change', update)
  })
  onBeforeUnmount(() => media?.removeEventListener('change', update))
  return compact
}

export function useSettingsDetailBack(back: DetailBack) {
  const navigation = inject(settingsNavigationKey, null)
  onMounted(() => { if (navigation) navigation.detailBack.value = back })
  onBeforeUnmount(() => {
    if (navigation?.detailBack.value === back) navigation.detailBack.value = null
  })
}

// Every master/detail panel retains its draft when returning to its list.
export function useSettingsDetail() {
  const detailOpen = ref(false)
  const openDetail = () => { detailOpen.value = true }
  const closeDetail = () => { detailOpen.value = false }
  useSettingsDetailBack(compact => {
    if (!compact || !detailOpen.value) return false
    closeDetail()
    return true
  })
  return { detailOpen, openDetail, closeDetail }
}
