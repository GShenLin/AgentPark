// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick, ref } from 'vue'
import WebFolderPickerDialog from '../src/components/WebFolderPickerDialog.vue'
import {
  canNavigateUpToRoots,
  getParentDirectory,
  shouldShowRootShortcuts,
} from '../src/components/folder-picker/folderPickerNavigation'
import type { DirectoryAccess } from '../src/folderPickerApi'

let cleanup: (() => void) | undefined

afterEach(() => {
  cleanup?.()
  cleanup = undefined
  document.body.innerHTML = ''
  vi.resetAllMocks()
})

async function flushUi() {
  await Promise.resolve()
  await nextTick()
  await Promise.resolve()
  await nextTick()
}

function mountPicker(directoryAccess: DirectoryAccess, initialPath = 'E:\\Project') {
  const open = ref(true)
  const onClose = vi.fn(() => { open.value = false })
  const onSelect = vi.fn()
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp({
    render: () => h(WebFolderPickerDialog, {
      open: open.value,
      initialPath,
      directoryAccess,
      onClose,
      onSelect,
    }),
  })
  app.mount(host)
  cleanup = () => {
    app.unmount()
    host.remove()
  }
  return { open, onClose, onSelect }
}

function buttonByText(text: string): HTMLButtonElement {
  const match = Array.from(document.body.querySelectorAll('button'))
    .find((button) => button.textContent?.trim() === text)
  if (!match) throw new Error(`Button not found: ${text}`)
  return match
}

describe('folderPickerNavigation', () => {
  it('computes parent directories and treats drive/UNC/POSIX roots as having no filesystem parent', () => {
    expect(getParentDirectory('E:\\Project\\AgentPark')).toBe('E:\\Project')
    expect(getParentDirectory('E:\\Project')).toBe('E:\\')
    expect(getParentDirectory('E:\\')).toBe('')
    expect(getParentDirectory('E:')).toBe('')
    expect(getParentDirectory('/home/user')).toBe('/home')
    expect(getParentDirectory('/home')).toBe('/')
    expect(getParentDirectory('/')).toBe('')
    expect(getParentDirectory('\\\\server\\share\\sub')).toBe('\\\\server\\share')
    expect(getParentDirectory('\\\\server\\share')).toBe('')
  })

  it('allows stepping up to roots overview on Windows drives but stops at POSIX root', () => {
    const windowsRoots = [
      { name: 'C:\\', path: 'C:\\', type: 'dir' as const },
      { name: 'E:\\', path: 'E:\\', type: 'dir' as const },
    ]
    const singleDrive = [{ name: 'C:\\', path: 'C:\\', type: 'dir' as const }]
    const posixRoot = [{ name: '/', path: '/', type: 'dir' as const }]

    expect(canNavigateUpToRoots('E:\\', false, false, windowsRoots)).toBe(true)
    expect(canNavigateUpToRoots('E:\\Project', true, false, windowsRoots)).toBe(false)
    expect(canNavigateUpToRoots('', false, true, windowsRoots)).toBe(false)
    expect(canNavigateUpToRoots('C:\\', false, false, singleDrive)).toBe(true)
    expect(canNavigateUpToRoots('/', false, false, posixRoot)).toBe(false)

    expect(shouldShowRootShortcuts('E:\\Project', false, windowsRoots)).toBe(true)
    expect(shouldShowRootShortcuts('', true, windowsRoots)).toBe(false)
    expect(shouldShowRootShortcuts('/home', false, posixRoot)).toBe(true)
    expect(shouldShowRootShortcuts('/', false, posixRoot)).toBe(false)
  })
})

describe('WebFolderPickerDialog', () => {
  it('steps up past a Windows drive root into the computer drive list and allows entering another drive', async () => {
    let drives = [
      { name: 'C:\\', path: 'C:\\', type: 'dir' as const },
      { name: 'E:\\', path: 'E:\\', type: 'dir' as const },
    ]
    const list = vi.fn(async (path: string) => {
      if (path === 'E:\\Project') {
        return {
          current_path: 'E:\\Project',
          parent_path: 'E:\\',
          files: [{ name: 'AgentPark', path: 'E:\\Project\\AgentPark', type: 'dir' as const }],
          roots: drives,
        }
      }
      if (path === 'E:\\') {
        return {
          current_path: 'E:\\',
          parent_path: null,
          files: [{ name: 'Project', path: 'E:\\Project', type: 'dir' as const }],
          roots: drives,
        }
      }
      if (path === 'C:\\') {
        return {
          current_path: 'C:\\',
          parent_path: null,
          files: [{ name: 'Users', path: 'C:\\Users', type: 'dir' as const }],
          roots: drives,
        }
      }
      return {
        current_path: 'E:\\Project',
        parent_path: 'E:\\',
        files: [],
        roots: drives,
      }
    })
    const create = vi.fn()
    const { onSelect } = mountPicker({ list, create }, 'E:\\Project')
    await flushUi()

    expect(document.body.querySelector('.folder-picker-current')?.textContent?.trim()).toBe('E:\\Project')
    expect(buttonByText('↑ 上一级').disabled).toBe(false)

    // E:\Project -> E:\
    buttonByText('↑ 上一级').click()
    await flushUi()
    expect(document.body.querySelector('.folder-picker-current')?.textContent?.trim()).toBe('E:\\')
    expect(buttonByText('↑ 上一级').disabled).toBe(false)

    // E:\ -> 此电脑 (drive list)
    buttonByText('↑ 上一级').click()
    await flushUi()
    expect(document.body.querySelector('.folder-picker-current')?.textContent?.trim()).toBe('此电脑')
    expect(buttonByText('↑ 上一级').disabled).toBe(true)
    expect(buttonByText('新建文件夹').disabled).toBe(true)
    expect(buttonByText('选择当前文件夹').disabled).toBe(true)
    expect(document.body.querySelector('.folder-picker-roots')).toBeNull()

    const listedDrives = Array.from(document.body.querySelectorAll('.folder-picker-directory .folder-picker-name'))
      .map((node) => node.textContent?.trim())
    expect(listedDrives).toEqual(['C:\\', 'E:\\'])

    // Refresh while at 此电脑 picks up newly mounted drives without leaving the drive list
    drives = [...drives, { name: 'F:\\', path: 'F:\\', type: 'dir' as const }]
    buttonByText('刷新').click()
    await flushUi()
    expect(document.body.querySelector('.folder-picker-current')?.textContent?.trim()).toBe('此电脑')
    const refreshedDrives = Array.from(document.body.querySelectorAll('.folder-picker-directory .folder-picker-name'))
      .map((node) => node.textContent?.trim())
    expect(refreshedDrives).toEqual(['C:\\', 'E:\\', 'F:\\'])

    // Enter C:\ from drive list
    const cDriveButton = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.folder-picker-directory'))
      .find((btn) => btn.textContent?.includes('C:\\'))
    expect(cDriveButton).toBeTruthy()
    cDriveButton!.click()
    await flushUi()

    expect(document.body.querySelector('.folder-picker-current')?.textContent?.trim()).toBe('C:\\')
    expect(buttonByText('↑ 上一级').disabled).toBe(false)
    expect(buttonByText('选择当前文件夹').disabled).toBe(false)
    buttonByText('选择当前文件夹').click()
    expect(onSelect).toHaveBeenCalledWith('C:\\')
  })

  it('disables going up at POSIX root when only / is present', async () => {
    const list = vi.fn(async () => ({
      current_path: '/',
      parent_path: null,
      files: [{ name: 'home', path: '/home', type: 'dir' as const }],
      roots: [{ name: '/', path: '/', type: 'dir' as const }],
    }))
    mountPicker({ list, create: vi.fn() }, '/')
    await flushUi()

    expect(document.body.querySelector('.folder-picker-current')?.textContent?.trim()).toBe('/')
    expect(buttonByText('↑ 上一级').disabled).toBe(true)
  })
})
