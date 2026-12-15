import { STUDIO_PATHS } from '../../../scripts/next-runtime.mjs'

// Export only concrete known paths. nginx supplies the root shell for legacy
// production subpaths; next.config supplies that fallback explicitly in dev.
export const dynamicParams = false

export function generateStaticParams() {
  return STUDIO_PATHS.map((pathname) => ({ slug: pathname.split('/').filter(Boolean) }))
}

// This static route is shared by every campaign. Keep visitor tags out of
// the preview identity and leave signed-in and other routes on layout defaults.
export async function generateMetadata({ params }) {
  const { slug } = await params
  if (slug?.length !== 1 || slug[0] !== 'try') return {}

  const title = 'Try the rooftop CAD demo | Leaf Automation Studio'
  const description = 'Count 2,345 solar panels, find the ones near the array boundary and undo a sample edit in your browser. No sign-in required.'
  const origin = 'https://studio.leafautomation.ai'
  const images = [{
    url: origin + '/studio-rooftop-v1.png', width: 1200, height: 630,
    alt: 'How many of the 2,345 solar panels are within 60 inches of the array boundary?',
  }]
  return {
    title, description,
    openGraph: { type: 'website', url: origin + '/try?demo=1', title, description, images },
    twitter: { card: 'summary_large_image', title, description, images },
  }
}

export default function StudioPage() {
  // The persistent layout owns the browser application, not this route leaf.
  return null
}
