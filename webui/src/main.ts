import { createApp, defineAsyncComponent } from 'vue'
import './style.css'
import './styles/settingsSplit.css'
import './styles/chatAppearance.css'
import './styles/workspaceDefault.css'
import './styles/workspaceNoirGold.css'
import './styles/desktopSurfaces.css'
import './styles/voicePane.css'
import './styles/nodeConfigDisclosures.css'
import './styles/desktopChat.css'
import 'katex/dist/katex.min.css'
import { isCloudPortal, isPeerBoard } from './portal/environment'
import { initializeI18n } from './i18n'
import { initializeWorkspacePreferences } from './workspacePreferences'
import { PHONE_PREVIEW_PARAM } from './mobile/phonePreviewLocation'
import { installAndroidBackNavigation } from './mobile/androidBackNavigation'

import { installAndroidNotifications } from './mobile/androidNotifications'
import { installAndroidPhoneBinding } from './mobile/androidPhoneBinding'

installAndroidNotifications()
installAndroidPhoneBinding()
initializeI18n()
initializeWorkspacePreferences()
installAndroidBackNavigation()
// Keep the device directory/signaling shell independent from the full Board.
// The portal preloads the Board while ICE and request routing are prepared.
const root = window.agentParkNodeWindow
  ? () => import('./DesktopPopupApp.vue')
  : window.self === window.top && new URLSearchParams(window.location.search).get(PHONE_PREVIEW_PARAM) === '1'
    ? () => import('./mobile/PhoneBrowserPreview.vue')
    : isPeerBoard() ? () => import('./portal/PeerBoardRoot.vue')
    : isCloudPortal() ? () => import('./portal/PortalRoot.vue') : () => import('./App.vue')
createApp(defineAsyncComponent(root)).mount('#app')
