import { useEffect, useMemo, useRef, useSyncExternalStore } from 'react'
import * as auth from '../../auth.js'
import { getDrawingUploadStatus, getGuestUploadPolicy, getUploadedDrawingIntake, subscribeUnauthorized, uploadDrawing } from '../../api.js'
import createDrawingUploadController from './createDrawingUploadController.js'

const services = {
  policy: getGuestUploadPolicy,
  signedIn: () => { try { return auth.isSignedIn() === true } catch { return false } },
  upload: (file, engine) => uploadDrawing(file, null, engine),
  status: getDrawingUploadStatus,
  intake: getUploadedDrawingIntake,
  wait: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
}

export default function useDrawingUploadController({ onReady, autoLoadPolicy = true } = {}) {
  const onReadyRef = useRef(onReady)
  onReadyRef.current = onReady
  const controllerRef = useRef(null)
  if (!controllerRef.current) {
    controllerRef.current = createDrawingUploadController({ services, onReady: (result) => onReadyRef.current?.(result) })
  }
  const controller = controllerRef.current
  const state = useSyncExternalStore(controller.subscribe, controller.getSnapshot, controller.getSnapshot)
  useEffect(() => {
    controller.start()
    if (autoLoadPolicy) controller.loadPolicy()
    return () => controller.dispose()
  }, [controller, autoLoadPolicy])
  useEffect(() => {
    let unsubscribe = () => {}
    try { unsubscribe = auth.subscribeTokenStored(() => controller.refreshAccess()) || unsubscribe } catch {}
    return unsubscribe
  }, [controller])
  useEffect(() => {
    let unsubscribe = () => {}
    try { unsubscribe = subscribeUnauthorized(() => controller.refreshAccess()) || unsubscribe } catch {}
    return unsubscribe
  }, [controller])
  const actions = useMemo(
    () => ({ upload: controller.upload, cancel: controller.cancel, clearError: controller.clearError, refreshPolicy: controller.loadPolicy, refreshAccess: controller.refreshAccess, setEngine: controller.setEngine }),
    [controller],
  )
  return { ...state, actions, subscribeReady: controller.subscribeReady, getSnapshot: controller.getSnapshot }
}
