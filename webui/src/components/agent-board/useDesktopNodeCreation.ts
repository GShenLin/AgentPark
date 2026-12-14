import { watch, type Ref } from 'vue'
import { useGlobalState } from '../../composables/useGlobalState'

type Point = { x: number; y: number }
export type NodeCreationMenu = { openAt: (board: Point, projectId: string | null) => void }

/** Open the same creation menu from the sidebar and the tray. */
export function useDesktopNodeCreation(options: {
  ready: () => boolean
  board: Ref<HTMLElement | null>
  menu: Ref<NodeCreationMenu | null>
  toBoard: (point: Point) => Point
}) {
  const { nodeCreationRequest } = useGlobalState()
  watch(
    () => [options.ready(), options.board.value, options.menu.value, nodeCreationRequest.value] as const,
    ([ready, board, menu, request]) => {
      if (!ready || !board || !menu) return
      const url = new URL(window.location.href)
      const fromTray = url.searchParams.get('desktop_action') === 'new-node'
      if (!fromTray && !request) return
      const bounds = board.getBoundingClientRect()
      if (!bounds.width || !bounds.height) return
      const point = { x: bounds.left + bounds.width / 2, y: bounds.top + Math.min(100, bounds.height / 2) }
      menu.openAt(options.toBoard(point), request?.projectId ?? null)
      if (request) nodeCreationRequest.value = null
      if (fromTray) {
        url.searchParams.delete('desktop_action')
        window.history.replaceState(window.history.state, '', url)
      }
    },
    { immediate: true, flush: 'post' },
  )
}
