const address = 'contact@leafautomation.ai'

function email(subject) {
  return 'mailto:' + address + '?subject=' + encodeURIComponent(subject)
}

export function PricingContact({ compact = false }) {
  const pricing = <a href={email('Automation Studio pricing')}>Email about Studio pricing</a>
  if (compact) return <span className="sheet-cta-note">{pricing}</span>
  return (
    <div className="studio-pricing-contact">
      <div>
        {pricing}
        <a href={email('Studio quote request')}>Request an enterprise quote</a>
        <a href={email('Studio quote or invoice help')}>Get help with a quote or invoice</a>
      </div>
      <span>{address}</span>
    </div>
  )
}
