import StudioClient from './StudioClient.jsx'
import { ENV_STUDIO_CONCEPT_C } from '../projects/flag.js'
import { INVESTOR_LINK_CAPTURE_SOURCE } from '../lib/investorLinkCapture.js'

export const metadata = {
  title: 'Leaf Automation Studio',
  description: 'Build tools and apps in one shared workspace.',
  robots: { index: false, follow: false },
  icons: {
    icon: ENV_STUDIO_CONCEPT_C
      ? "data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%20100%20100'%3E%3Crect%20x='26'%20y='26'%20width='48'%20height='48'%20rx='8'%20transform='rotate(45%2050%2050)'%20fill='%2322c55e'/%3E%3C/svg%3E"
      : "data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%20100%20100'%3E%3Crect%20x='26'%20y='26'%20width='48'%20height='48'%20rx='8'%20transform='rotate(45%2050%2050)'%20fill='%231e6b45'/%3E%3C/svg%3E",
  },
}

export const viewport = { width: 'device-width', initialScale: 1, viewportFit: 'cover' }

export default function RootLayout({ children }) {
  return (
    <html lang="en" data-studio-concept={ENV_STUDIO_CONCEPT_C ? 'c' : undefined}>
      <head>
        <script dangerouslySetInnerHTML={{ __html: INVESTOR_LINK_CAPTURE_SOURCE }} />
        <link rel="preload" href={ENV_STUDIO_CONCEPT_C ? '/fonts/inter-tight-400-latin.woff2' : '/fonts/barlow-400-latin.woff2'} as="font" type="font/woff2" crossOrigin="anonymous" />
        {ENV_STUDIO_CONCEPT_C && <link rel="preload" href="/fonts/inter-latin-var.woff2" as="font" type="font/woff2" crossOrigin="anonymous" />}
        <link rel="preload" href="/fonts/ibm-plex-mono-400-latin.woff2" as="font" type="font/woff2" crossOrigin="anonymous" />
      </head>
      <body><div id="root"><StudioClient /></div>{children}</body>
    </html>
  )
}
