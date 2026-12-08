// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

vi.mock('../../telemetry.js', () => ({ track: vi.fn() }))
vi.mock('../../engineChanges.js', () => ({
  listEngineChanges: vi.fn(() => Promise.resolve({ kind: 'forbidden' })),
}))
vi.mock('../../converse.js', () => ({
  openStream: vi.fn(() => ({ close: vi.fn() })),
  postMessage: vi.fn(),
  resolveApproval: vi.fn(),
  listPendingApprovals: vi.fn(() => Promise.resolve([])),
  cancelTurn: vi.fn(),
  classifyAgentError: vi.fn(() => 'unreachable'),
}))

import ConversePanel from '../ConversePanel.jsx'
import {
  DEFAULT_CHAT_WIDTH,
  MIN_CHAT_HEIGHT,
  MIN_CHAT_WIDTH,
  chatSizeStorageKey,
  clampChatHeight,
  clampChatWidth,
  defaultChatWidth,
  readStoredChatSize,
  writeStoredChatSize,
} from './useChatPanelSize.js'

const originalInnerWidth = window.innerWidth
const originalInnerHeight = window.innerHeight

function setViewport(width, height) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: width })
  Object.defineProperty(window, 'innerHeight', { configurable: true, writable: true, value: height })
}

beforeEach(() => {
  setViewport(1600, 900)
  window.localStorage.clear()
  document.documentElement.style.removeProperty('--leaf-chat-width')
})

afterEach(() => {
  cleanup()
  setViewport(originalInnerWidth, originalInnerHeight)
  window.localStorage.clear()
  document.documentElement.style.removeProperty('--leaf-chat-width')
  vi.restoreAllMocks()
})

describe('chat panel sizing & persistence helpers', () => {
  it('picks a 560-720px default on 1440-1920px screens and caps at 45% viewport', () => {
    expect(defaultChatWidth(1440)).toBe(DEFAULT_CHAT_WIDTH)
    expect(defaultChatWidth(1920)).toBe(DEFAULT_CHAT_WIDTH)
    expect(defaultChatWidth(1440)).toBeGreaterThanOrEqual(560)
    expect(defaultChatWidth(1440)).toBeLessThanOrEqual(720)
    expect(defaultChatWidth(1440)).toBeLessThanOrEqual(Math.floor(1440 * 0.45))

    expect(defaultChatWidth(1000)).toBe(450)
    expect(defaultChatWidth(600)).toBe(MIN_CHAT_WIDTH)
  })

  it('clamps width and height to min bounds and viewport ratios', () => {
    expect(clampChatWidth(120, 1600)).toBe(MIN_CHAT_WIDTH)
    expect(clampChatWidth(1200, 1600)).toBe(Math.floor(1600 * 0.45))
    expect(clampChatWidth(620, 1600)).toBe(620)

    expect(clampChatHeight(100, 900)).toBe(MIN_CHAT_HEIGHT)
    expect(clampChatHeight(850, 900)).toBe(Math.floor(900 * 0.8))
    expect(clampChatHeight(480, 900)).toBe(480)
  })

  it('persists width and height per user scope and isolates scopes', () => {
    const keyA = chatSizeStorageKey('user-a')
    const keyB = chatSizeStorageKey('user-b')
    expect(keyA).not.toBe(keyB)

    writeStoredChatSize({ width: 680, height: 520 }, { scopeKey: 'user-a' })
    expect(readStoredChatSize({ scopeKey: 'user-a' })).toEqual({ width: 680, height: 520 })
    expect(readStoredChatSize({ scopeKey: 'user-b' })).toEqual({ width: null, height: null })
  })

  it('works cleanly when localStorage throws', () => {
    const throwingStorage = {
      getItem: () => { throw new Error('storage blocked') },
      setItem: () => { throw new Error('storage blocked') },
      removeItem: () => { throw new Error('storage blocked') },
    }
    expect(readStoredChatSize({ scopeKey: 'user-a', storage: throwingStorage })).toEqual({ width: null, height: null })
    expect(writeStoredChatSize({ width: 640, height: 420 }, { scopeKey: 'user-a', storage: throwingStorage })).toBe(false)
  })
})

describe('ConversePanel resize handles and persistence', () => {
  it('renders width and height resize handles, resizes with keyboard, persists across remount, and resets on double-click', () => {
    const { container, unmount } = render(
      <ConversePanel sessionId="session-1" onDismiss={vi.fn()} userTurns={[]} />,
    )

    const widthHandle = screen.getByTestId('converse-resize-width')
    const heightHandle = screen.getByTestId('converse-resize-height')
    expect(widthHandle.getAttribute('role')).toBe('separator')
    expect(heightHandle.getAttribute('role')).toBe('separator')

    // ArrowLeft widens the right-hand rail by 24px (640 -> 664)
    fireEvent.keyDown(widthHandle, { key: 'ArrowLeft' })
    const section = container.querySelector('.converse-card')
    expect(section.style.getPropertyValue('--leaf-chat-width')).toBe('664px')
    expect(document.documentElement.style.getPropertyValue('--leaf-chat-width')).toBe('664px')

    // ArrowDown increases custom height from default min/rendered height
    fireEvent.keyDown(heightHandle, { key: 'ArrowDown' })
    expect(section.getAttribute('data-resized-height')).toBe('true')
    const savedHeight = section.style.getPropertyValue('--leaf-chat-height')
    expect(savedHeight).toMatch(/^\d+px$/)

    unmount()

    // Remounting restores the persisted width and height
    const second = render(
      <ConversePanel sessionId="session-1" onDismiss={vi.fn()} userTurns={[]} />,
    )
    const remounted = second.container.querySelector('.converse-card')
    expect(remounted.style.getPropertyValue('--leaf-chat-width')).toBe('664px')
    expect(remounted.style.getPropertyValue('--leaf-chat-height')).toBe(savedHeight)

    // Double-click resets to defaults
    fireEvent.doubleClick(screen.getByTestId('converse-resize-width'))
    expect(remounted.style.getPropertyValue('--leaf-chat-width')).toBe('')
    expect(remounted.getAttribute('data-resized-width')).toBeNull()
    fireEvent.doubleClick(screen.getByTestId('converse-resize-height'))
    expect(remounted.style.getPropertyValue('--leaf-chat-height')).toBe('')
    expect(remounted.getAttribute('data-resized-height')).toBeNull()
  })
})
