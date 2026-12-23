import { useStore } from '@nanostores/react'
import { type ComponentProps, useId, useRef, useState } from 'react'

import { FadeScroll } from '@/components/ui/fade-scroll'
import { useI18n } from '@/i18n'
import { $portalRecentAllAgents, $portalRecentSectionHeight, $portalRecentSectionOpen, $portalRecentShowDetails } from '@/store/agent-sidebar-preferences'

import { FocusedSessionList } from './focused-session-list'
import { PortalSectionHeader } from './portal/portal-section-header'
import { SectionDetailsToggle, SectionResizeHandle } from './simplified-pinned-sessions'

/** Shown chats before "Show more". */
const RECENT_CAP = 5

/** The selected agent's (or every agent's) unpinned chats in one flat list, so they need no card
 *  expanded to be found.
 *  Drawn only while it holds rows (null otherwise); also the unpin target, like the Agents section. */
export function SimplifiedRecentSessions({
  acrossAgents,
  ...props
}: Omit<ComponentProps<typeof FocusedSessionList>, 'cap'> & {
  /** Used when Recent spans every agent: each row names its agent and opens on the machine owning it. */
  acrossAgents: Pick<ComponentProps<typeof FocusedSessionList>, 'agentLabel' | 'onResumeSession'>
}) {
  const { t } = useI18n()
  const open = useStore($portalRecentSectionOpen)
  const allAgents = useStore($portalRecentAllAgents)
  const showDetails = useStore($portalRecentShowDetails)
  const [showAll, setShowAll] = useState(false)
  const height = useStore($portalRecentSectionHeight)
  const sectionRef = useRef<HTMLElement | null>(null)
  const sectionId = useId()
  const resized = open && height !== null

  if (props.sessions.length === 0) {
    return null
  }

  return (
    <section
      aria-label={t.simplifiedAgents.recent}
      className="portal-section"
      data-details-hidden={showDetails ? undefined : ''}
      data-open={open}
      data-resized={resized ? '' : undefined}
      data-session-unpin-drop=""
      data-slot="recent-section"
      id={sectionId}
      ref={sectionRef}
      style={resized ? { maxHeight: height } : undefined}
    >
      <PortalSectionHeader
        action={
          // Only a list spanning agents has a name to hide on its rows.
          open &&
          allAgents && (
            <SectionDetailsToggle
              details={$portalRecentShowDetails}
              hideLabel={t.sidebar.hidePinnedDetails}
              showLabel={t.sidebar.showPinnedDetails}
            />
          )
        }
        label={t.simplifiedAgents.recent}
        onToggle={() => $portalRecentSectionOpen.set(!open)}
        open={open}
      />
      {open && (
        <FadeScroll className="portal-section-scroll" maxHeight="none">
          <FocusedSessionList
            {...props}
            {...(allAgents && { ...acrossAgents, agentDetails: showDetails, openSurface: 'agent' as const, showAgent: true })}
            cap={{ limit: RECENT_CAP, showAll, strict: true, onToggle: () => setShowAll(current => !current) }}
          />
        </FadeScroll>
      )}
      {open && (
        <SectionResizeHandle
          height={$portalRecentSectionHeight}
          label={t.simplifiedAgents.resizeRecent}
          sectionId={sectionId}
          sectionRef={sectionRef}
        />
      )}
    </section>
  )
}
