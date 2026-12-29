import { configDefaults, defineConfig, mergeConfig } from 'vitest/config'
import { sharedConfig } from './vite.config'

const voiceUi = 'src/voice/workspaceVoice.test.ts'
const composerDom = ['tests/mentionTextInput.test.ts', 'tests/composerMentions.test.ts', 'tests/groupMentions.test.ts', 'tests/selectionSend.test.ts', 'tests/gitDiffAskAi.test.ts', 'tests/gitHistoryGraph.test.ts']
const workspaceUi = [
  'tests/nodeWindowConversation.test.ts', 'tests/nodeSessionStatus.test.ts', 'tests/nodeSessionGrouping.test.ts', 'tests/nodeSessionContextMenu.test.ts', 'tests/canvasNodeCreateMenu.test.ts',
  'tests/nodeContextMenu.test.ts', 'tests/interactionWindow.test.ts', 'tests/knowledgeSettingsPanel.test.ts', 'tests/deviceChatInbox.test.ts',
  'tests/workspacePersonalAvatar.test.ts',
  'tests/mentionPicker.test.ts',
  'tests/gatewayAccountDeviceBilling.test.ts',
  'tests/desktopDirectoryRename.test.ts',
]
export default mergeConfig(sharedConfig, defineConfig({
  test: {
    projects: [
      { extends: true, test: { name: 'unit', exclude: [...configDefaults.exclude, voiceUi, ...composerDom, ...workspaceUi] } },
      { extends: true, test: { name: 'composer-dom', include: composerDom, environment: 'happy-dom' } },
      { extends: true, test: { name: 'voice-ui', include: [voiceUi], environment: './src/voice/rendererTestEnvironment.ts' } },
      { extends: true, test: { name: 'workspace-ui', include: workspaceUi, environment: './src/voice/rendererTestEnvironment.ts' } },
    ],
  },
}))
