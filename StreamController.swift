import AVFoundation
import CoreImage
import UIKit

final class StreamController: NSObject, ObservableObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    static let port: UInt16 = 8080

    @Published var status = "Iniciando..."
    @Published var addresses: [String] = []
    @Published var networkMode = false
    let key: String
    let session = AVCaptureSession()

    private let output = AVCaptureVideoDataOutput()
    private let sessionQueue = DispatchQueue(label: "camera.session")
    private let frameQueue = DispatchQueue(label: "camera.frames")
    private let ciContext = CIContext()
    private var server: MjpegServer
    private var useFront = false
    private var lastOrientation: UIDeviceOrientation = .landscapeLeft
    private var clients = 0
    private var started = false
    private var jpegQuality: Double = 1.0
    private var targetFps: Int = 24
    private var targetRes = "1080"
    private var currentDevice: AVCaptureDevice?
    private let qualityLock = NSLock()

    override init() {
        key = String(format: "%04d", Int.random(in: 0...9999))
        server = MjpegServer(port: StreamController.port, key: key, loopbackOnly: true)
        super.init()
        wireServer()
        UIApplication.shared.isIdleTimerDisabled = true
        UIDevice.current.beginGeneratingDeviceOrientationNotifications()
        NotificationCenter.default.addObserver(forName: UIDevice.orientationDidChangeNotification,
                                               object: nil, queue: .main) { [weak self] _ in
            let o = UIDevice.current.orientation
            if o.isPortrait || o.isLandscape { self?.lastOrientation = o }
        }
        let o = UIDevice.current.orientation
        if o.isPortrait || o.isLandscape { lastOrientation = o }
    }

    func start() {
        guard !started else { return }
        started = true
        AVCaptureDevice.requestAccess(for: .video) { granted in
            guard granted else {
                DispatchQueue.main.async { self.status = "Falta permiso de camara (Ajustes > Camara USB)" }
                return
            }
            self.sessionQueue.async {
                self.configureSession()
                self.session.startRunning()
            }
            do {
                try self.server.start()
            } catch {
                DispatchQueue.main.async { self.status = "No se pudo abrir el puerto: \(error.localizedDescription)" }
                return
            }
            DispatchQueue.main.async {
                self.addresses = StreamController.localIPv4Addresses()
                self.refreshStatus()
            }
        }
    }

    private func wireServer() {
        server.onQuality = { [weak self] q in self?.setQuality(q) }
        server.onFps = { [weak self] f in self?.setFps(f) }
        server.onResolution = { [weak self] r in self?.setResolution(r) }
        server.onClientsChanged = { [weak self] n in
            self?.clients = n
            self?.refreshStatus()
        }
    }

    /// Modo red (Wi-Fi / punto de acceso): solo para pruebas. Por defecto, solo cable USB.
    func setNetworkMode(_ on: Bool) {
        guard on != networkMode else { return }
        networkMode = on
        server.stop()
        server = MjpegServer(port: StreamController.port, key: key, loopbackOnly: !on)
        wireServer()
        refreshAddresses()
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { [weak self] in
            guard let self = self else { return }
            do {
                try self.server.start()
            } catch {
                self.status = "No se pudo abrir el puerto: \(error.localizedDescription)"
            }
        }
    }

    /// Resolucion de la camara pedida por el PC: "720", "1080" o "4k".
    private func setResolution(_ r: String) {
        sessionQueue.async {
            guard r != self.targetRes else { return }
            self.targetRes = r
            self.configureSession()
        }
    }

    private func setQuality(_ q: Double) {
        qualityLock.lock(); jpegQuality = q; qualityLock.unlock()
    }

    private func setFps(_ f: Int) {
        sessionQueue.async {
            self.targetFps = f
            self.applyFrameRate()
        }
    }

    /// Fija los cuadros por segundo de la camara (si el formato actual lo permite).
    private func applyFrameRate() {
        guard let device = currentDevice else { return }
        let fps = Double(targetFps)
        let supported = device.activeFormat.videoSupportedFrameRateRanges.contains {
            $0.minFrameRate <= fps && fps <= $0.maxFrameRate
        }
        guard supported else { return }
        do {
            try device.lockForConfiguration()
            let duration = CMTime(value: 1, timescale: CMTimeScale(targetFps))
            device.activeVideoMinFrameDuration = duration
            device.activeVideoMaxFrameDuration = duration
            device.unlockForConfiguration()
        } catch {
            // si no se puede, la camara sigue con su velocidad normal
        }
    }

    private func currentQuality() -> Double {
        qualityLock.lock(); defer { qualityLock.unlock() }
        return jpegQuality
    }

    func switchCamera() {
        useFront.toggle()
        sessionQueue.async { self.configureSession() }
    }

    func refreshAddresses() {
        addresses = StreamController.localIPv4Addresses()
    }

    private func refreshStatus() {
        DispatchQueue.main.async {
            self.status = self.clients > 0 ? "Transmitiendo al PC" : "Esperando al PC (cable USB)..."
        }
    }

    private func configureSession() {
        session.beginConfiguration()
        session.inputs.forEach { session.removeInput($0) }
        let position: AVCaptureDevice.Position = useFront ? .front : .back
        guard let device = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: position),
              let input = try? AVCaptureDeviceInput(device: device),
              session.canAddInput(input) else {
            session.commitConfiguration()
            return
        }
        session.addInput(input)
        currentDevice = device
        // Resolucion pedida (4K, 1080p o 720p); si la camara no la soporta, usa la siguiente mejor
        let candidates: [AVCaptureSession.Preset]
        switch targetRes {
        case "4k": candidates = [.hd4K3840x2160, .hd1920x1080, .hd1280x720]
        case "720": candidates = [.hd1280x720]
        default: candidates = [.hd1920x1080, .hd1280x720]
        }
        for preset in candidates where session.canSetSessionPreset(preset) {
            session.sessionPreset = preset
            break
        }
        if session.outputs.isEmpty {
            output.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
            output.alwaysDiscardsLateVideoFrames = true
            output.setSampleBufferDelegate(self, queue: frameQueue)
            if session.canAddOutput(output) { session.addOutput(output) }
        }
        session.commitConfiguration()
        applyFrameRate()
    }

    /// Giro (grados horarios) que debe aplicar el PC para ver la imagen derecha.
    private func currentRotation() -> Int {
        var r: Int
        switch lastOrientation {
        case .landscapeLeft: r = 0
        case .landscapeRight: r = 180
        case .portrait: r = 90
        case .portraitUpsideDown: r = 270
        default: r = 0
        }
        if useFront { r = (r + 180) % 360 }   // la camara frontal viene girada al reves
        return r
    }

    // MARK: cuadros de video
    func captureOutput(_ output: AVCaptureOutput,
                       didOutput sampleBuffer: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        guard server.hasClients, let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        let image = CIImage(cvPixelBuffer: pixelBuffer)
        guard let colorSpace = CGColorSpace(name: CGColorSpace.sRGB),
              let jpeg = ciContext.jpegRepresentation(
                of: image, colorSpace: colorSpace,
                options: [kCGImageDestinationLossyCompressionQuality as CIImageRepresentationOption: currentQuality()])
        else { return }
        server.publish(jpeg: jpeg, rotation: currentRotation())
    }

    // MARK: direcciones IP del telefono
    static func localIPv4Addresses() -> [String] {
        var result: [String] = []
        var ifaddr: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifaddr) == 0, let first = ifaddr else { return [] }
        defer { freeifaddrs(ifaddr) }
        var ptr = first
        while true {
            let ifa = ptr.pointee
            if let addr = ifa.ifa_addr, addr.pointee.sa_family == UInt8(AF_INET) {
                let name = String(cString: ifa.ifa_name)
                if name.hasPrefix("en") || name.hasPrefix("bridge") {
                    var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
                    if getnameinfo(addr, socklen_t(addr.pointee.sa_len), &host, socklen_t(host.count),
                                   nil, 0, NI_NUMERICHOST) == 0 {
                        result.append(String(cString: host))
                    }
                }
            }
            guard let next = ifa.ifa_next else { break }
            ptr = next
        }
        return result
    }
}
