import { useCallback, useId, useRef, useState } from 'react'

function toValidatorList(validators) {
  if (!validators) return []
  return Array.isArray(validators) ? validators.filter((fn) => typeof fn === 'function')
    : typeof validators === 'function' ? [validators] : []
}

function safeIdPart(name) {
  return String(name).replace(/[^A-Za-z0-9_-]+/g, '-')
}

function readNodeValue(node) {
  if (!node) return ''
  if (node.type === 'checkbox') return Boolean(node.checked)
  return node.value ?? ''
}

function sameRecord(left, right) {
  const leftKeys = Object.keys(left)
  const rightKeys = Object.keys(right)
  if (leftKeys.length !== rightKeys.length) return false
  return leftKeys.every((key) => Object.prototype.hasOwnProperty.call(right, key) && left[key] === right[key])
}

/**
 * STA-06 field validation hook:
 * - Validates on blur or submit, never on first-entry keystrokes.
 * - Re-validates a field on change only while that field already shows an error
 *   so the message clears as soon as the user fixes it.
 * - Keeps the user's input on error.
 * - Connects each field to its error via aria-invalid and aria-describedby.
 * - Moves focus to the first invalid registered field on submit.
 */
export function useFieldValidation() {
  const baseId = useId()
  const [errors, setErrorsState] = useState({})
  const [touched, setTouchedState] = useState({})
  const [submitted, setSubmitted] = useState(false)

  const errorsRef = useRef({})
  const touchedRef = useRef({})
  const nodesRef = useRef(new Map())
  const refCallbacksRef = useRef(new Map())
  const extraRefsRef = useRef(new Map())
  const validatorsRef = useRef(new Map())
  const valueReadersRef = useRef(new Map())
  const renderedOrderRef = useRef([])
  renderedOrderRef.current = []

  const commitErrors = useCallback((nextErrors) => {
    errorsRef.current = nextErrors
    setErrorsState((prev) => (sameRecord(prev, nextErrors) ? prev : nextErrors))
  }, [])

  const commitTouched = useCallback((nextTouched) => {
    touchedRef.current = nextTouched
    setTouchedState((prev) => (sameRecord(prev, nextTouched) ? prev : nextTouched))
  }, [])

  const errorId = useCallback((name) => `${baseId}-${safeIdPart(name)}-error`, [baseId])

  const readValue = useCallback((name, overrides) => {
    if (overrides && Object.prototype.hasOwnProperty.call(overrides, name)) {
      return overrides[name]
    }
    const reader = valueReadersRef.current.get(name)
    if (reader) return reader()
    return readNodeValue(nodesRef.current.get(name))
  }, [])

  const collectValues = useCallback((overrides) => {
    const values = {}
    for (const name of renderedOrderRef.current) {
      values[name] = readValue(name, overrides)
    }
    if (overrides) {
      for (const [key, value] of Object.entries(overrides)) {
        values[key] = value
      }
    }
    return values
  }, [readValue])

  const evaluateField = useCallback((name, value, allValues) => {
    const list = validatorsRef.current.get(name) || []
    for (const validate of list) {
      const message = validate(value, allValues)
      if (typeof message === 'string' && message.trim()) return message
    }
    return null
  }, [])

  const validateField = useCallback((name, ...rest) => {
    const overrides = rest.length > 0 ? { [name]: rest[0] } : undefined
    const allValues = collectValues(overrides)
    const value = allValues[name]
    const message = evaluateField(name, value, allValues)

    if (!touchedRef.current[name]) {
      commitTouched({ ...touchedRef.current, [name]: true })
    }

    const nextErrors = { ...errorsRef.current }
    if (message) nextErrors[name] = message
    else delete nextErrors[name]
    commitErrors(nextErrors)
    return message
  }, [collectValues, commitErrors, commitTouched, evaluateField])

  const validateAll = useCallback((valuesOverride) => {
    const names = [...renderedOrderRef.current]
    const allValues = collectValues(valuesOverride)
    const nextErrors = {}
    const nextTouched = { ...touchedRef.current }

    for (const name of names) {
      nextTouched[name] = true
      const message = evaluateField(name, allValues[name], allValues)
      if (message) nextErrors[name] = message
    }

    commitTouched(nextTouched)
    commitErrors(nextErrors)
    setSubmitted(true)
    return Object.keys(nextErrors).length === 0
  }, [collectValues, commitErrors, commitTouched, evaluateField])

  const focusFirstInvalid = useCallback((targetErrors) => {
    const active = targetErrors || errorsRef.current
    for (const name of renderedOrderRef.current) {
      if (active[name]) {
        const node = nodesRef.current.get(name)
        if (node && typeof node.focus === 'function') {
          node.focus()
          return name
        }
      }
    }
    return null
  }, [])

  const setFieldError = useCallback((name, message) => {
    const nextErrors = { ...errorsRef.current }
    if (typeof message === 'string' && message.trim()) {
      nextErrors[name] = message
      if (!touchedRef.current[name]) {
        commitTouched({ ...touchedRef.current, [name]: true })
      }
    } else {
      delete nextErrors[name]
    }
    commitErrors(nextErrors)
  }, [commitErrors, commitTouched])

  const clearErrors = useCallback(() => {
    commitErrors({})
  }, [commitErrors])

  const reset = useCallback(() => {
    commitErrors({})
    commitTouched({})
    setSubmitted(false)
  }, [commitErrors, commitTouched])

  const getRefCallback = useCallback((name) => {
    let callback = refCallbacksRef.current.get(name)
    if (!callback) {
      callback = (node) => {
        if (node) {
          nodesRef.current.set(name, node)
        } else {
          nodesRef.current.delete(name)
        }
        const extra = extraRefsRef.current.get(name)
        if (typeof extra === 'function') extra(node)
        else if (extra && typeof extra === 'object') extra.current = node
      }
      refCallbacksRef.current.set(name, callback)
    }
    return callback
  }, [])

  const register = (name, validators, options = {}) => {
    if (!renderedOrderRef.current.includes(name)) {
      renderedOrderRef.current.push(name)
    }
    validatorsRef.current.set(name, toValidatorList(validators))

    if (typeof options.getValue === 'function') {
      valueReadersRef.current.set(name, options.getValue)
    } else if (Object.prototype.hasOwnProperty.call(options, 'value')) {
      const latest = options.value
      valueReadersRef.current.set(name, () => latest)
    } else {
      valueReadersRef.current.delete(name)
    }

    if (options.ref) extraRefsRef.current.set(name, options.ref)
    else extraRefsRef.current.delete(name)

    const fieldError = errors[name]
    const describedBy = [options.describedBy, fieldError ? errorId(name) : null]
      .filter(Boolean)
      .join(' ') || undefined

    return {
      name,
      ref: getRefCallback(name),
      'aria-invalid': fieldError ? true : undefined,
      'aria-describedby': describedBy,
      onBlur: (event) => {
        options.onBlur?.(event)
        const nextValue = typeof options.getValue === 'function'
          ? options.getValue()
          : event?.target ? readNodeValue(event.target) : readValue(name)
        validateField(name, nextValue)
      },
      onChange: (event) => {
        options.onChange?.(event)
        if (errorsRef.current[name]) {
          const nextValue = event?.target ? readNodeValue(event.target) : readValue(name)
          validateField(name, nextValue)
        }
      },
    }
  }

  const activeErrorNames = Object.keys(errors).filter((name) => Boolean(errors[name]))
  const errorCount = activeErrorNames.length
  const summaryText = submitted && errorCount > 0
    ? (errorCount === 1
      ? '1 field needs attention before submitting.'
      : `${errorCount} fields need attention before submitting.`)
    : ''

  return {
    register,
    errors,
    touched,
    submitted,
    errorCount,
    summaryText,
    errorId,
    validateField,
    validateAll,
    focusFirstInvalid,
    setFieldError,
    clearErrors,
    reset,
  }
}

export default useFieldValidation
