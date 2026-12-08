import './profileWelcome.css'

// The authoring demo profile's signed-out first screen (operator 2026-12-07):
// one centered card over the empty canvas, in place of the "You're not signed
// in" banner and the empty-canvas line. App mounts it only inside the profile
// (studioAvailability.js profileHidesChrome('signed-out.welcome')) and hands it
// the same two handlers the banner uses. No Sign in without a handler (auth
// not configured), so the card never shows a control that cannot work.
export default function ProfileWelcome({ onSignIn = null, onDemo }) {
  return (
    <section className="profile-welcome" role="region" aria-labelledby="profile-welcome-title">
      <div className="profile-welcome-card">
        <h2 id="profile-welcome-title">Build CAD tools by describing them</h2>
        <p>Open a drawing, ask for a tool, and run it on the drawing, right in your browser.</p>
        <div className="profile-welcome-actions">
          {typeof onSignIn === 'function' && <button type="button" className="btn primary" onClick={() => onSignIn()}>Sign in</button>}
          <button type="button" className={typeof onSignIn === 'function' ? 'btn ghost' : 'btn primary'} onClick={() => onDemo?.()}>Explore the demo</button>
        </div>
        <a className="profile-welcome-starter" href="/sample.dxf" download="leaf-starter-rooftop.dxf"
          style={{ display: 'inline-block', marginTop: 12, fontSize: 13, color: 'var(--accent, #38bdf8)' }}>Download starter CAD (.dxf)</a>
      </div>
    </section>
  )
}
