// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, expect, it } from 'vitest'

import { StableNavigateProvider } from '@/app/stable-navigate'
import { RootTooltipProvider } from '@/components/ui/tooltip'
import {
  $portalRecentAllAgents,
  $portalRecentSectionHeight,
  $portalRecentSectionOpen,
  $portalRecentShowDetails
} from '@/store/agent-sidebar-preferences'
import { makeSessionInfo } from '@/test/session-info'

import { SimplifiedRecentSessions } from './simplified-recent-sessions'

const noop = () => {}

beforeEach(() => {
  $portalRecentSectionOpen.set(true)
  $portalRecentSectionHeight.set(null)
  $portalRecentAllAgents.set(false)
  $portalRecentShowDetails.set(true)
})
afterEach(cleanup)

it('folds to the newest chats, unread or not, and offers a resize strip', () => {
  // Newest first, as the sidebar hands them over. The two oldest are unread and recent enough that an
  // agent card would lift them above its fold; Recent must not.
  const sessions = [7, 6, 5, 4, 3, 2, 1].map(n =>
    makeSessionInfo({ id: `s${n}`, last_active: Date.now() / 1000 - (8 - n), title: `Chat ${n}`, unread: n < 3 })
  )

  render(
    <MemoryRouter>
      <StableNavigateProvider>
        <RootTooltipProvider>
          <SimplifiedRecentSessions
            acrossAgents={{ onResumeSession: noop }}
            ambiguousIds={new Set()}
            onArchiveSession={noop}
            onBranchSession={noop}
            onDeleteSession={noop}
            onResumeSession={noop}
            onUpdate={noop}
            pinnedIds={new Set()}
            sessions={sessions}
          />
        </RootTooltipProvider>
      </StableNavigateProvider>
    </MemoryRouter>
  )

  expect(screen.getAllByText(/^Chat \d$/).map(node => node.textContent)).toEqual([
    'Chat 7',
    'Chat 6',
    'Chat 5',
    'Chat 4',
    'Chat 3'
  ])
  expect(screen.getByRole('separator', { name: 'Resize Recent' })).toBeTruthy()
})

it('hides the agent name on its rows from the header eye, only while spanning agents', () => {
  const view = () =>
    render(
      <MemoryRouter>
        <StableNavigateProvider>
          <RootTooltipProvider>
            <SimplifiedRecentSessions
              acrossAgents={{ agentLabel: () => 'Mok', onResumeSession: noop }}
              ambiguousIds={new Set()}
              onArchiveSession={noop}
              onBranchSession={noop}
              onDeleteSession={noop}
              onResumeSession={noop}
              onUpdate={noop}
              pinnedIds={new Set()}
              sessions={[makeSessionInfo({ id: 's1', title: 'One' })]}
            />
          </RootTooltipProvider>
        </StableNavigateProvider>
      </MemoryRouter>
    )

  view()
  expect(screen.queryByRole('button', { name: 'Hide profile and gateway' })).toBeNull()
  cleanup()

  $portalRecentAllAgents.set(true)
  view()
  expect(screen.getByText('Mok')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Hide profile and gateway' }))
  expect(screen.queryByText('Mok')).toBeNull()
  expect(screen.getByRole('button', { name: 'Show profile and gateway' })).toBeTruthy()
})
