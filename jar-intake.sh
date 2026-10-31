#!/usr/bin/env bash

set -euo pipefail

# ============================================================
# JAR Reverse Engineering - CodeToDoc Intake
#
# Uso:
#   ./jar-intake.sh libreria.jar
#   ./jar-intake.sh ./librerias
#
# Resultado:
#   ./jar-workspace/
#       <nombre-libreria>/
#           source/
#           resources/
#           metadata/
#           extracted/
#           original/
# ============================================================

VINEFLOWER_VERSION="1.11.2"
TOOLS_DIR="${HOME}/.jar-intake/tools"
VINEFLOWER_JAR="${TOOLS_DIR}/vineflower-${VINEFLOWER_VERSION}.jar"

OUTPUT_ROOT="${JAR_INTAKE_OUTPUT:-./jar-workspace}"

# ------------------------------------------------------------
# Utilidades
# ------------------------------------------------------------

info() {
    echo "[INFO] $*"
}

warn() {
    echo "[WARN] $*" >&2
}

error() {
    echo "[ERROR] $*" >&2
    exit 1
}

command_exists() {
    command -v "$1" >/dev/null 2>&1
}

# ------------------------------------------------------------
# Dependencias
# ------------------------------------------------------------

install_dependencies() {

    local missing=()

    command_exists java || missing+=("java")
    command_exists curl || missing+=("curl")
    command_exists unzip || missing+=("unzip")
    command_exists rsync || missing+=("rsync")

    if [ ${#missing[@]} -eq 0 ]; then
        info "Dependencias del sistema disponibles."
        return
    fi

    warn "Faltan dependencias: ${missing[*]}"

    if command_exists apt-get; then

        info "Instalando dependencias mediante apt..."

        sudo apt-get update
        sudo apt-get install -y \
            openjdk-21-jre-headless \
            curl \
            unzip \
            rsync

    elif command_exists dnf; then

        info "Instalando dependencias mediante dnf..."

        sudo dnf install -y \
            java-21-openjdk-headless \
            curl \
            unzip \
            rsync

    else
        error "Gestor de paquetes no soportado. Instala Java 17+, curl, unzip y rsync."
    fi
}

# ------------------------------------------------------------
# Vineflower
# ------------------------------------------------------------

install_vineflower() {

    mkdir -p "${TOOLS_DIR}"

    if [ -f "${VINEFLOWER_JAR}" ]; then
        info "Vineflower ya está instalado."
        return
    fi

    info "Descargando Vineflower ${VINEFLOWER_VERSION}..."

    local url
    url="https://github.com/Vineflower/vineflower/releases/download/${VINEFLOWER_VERSION}/vineflower-${VINEFLOWER_VERSION}.jar"

    curl -fL \
        "${url}" \
        -o "${VINEFLOWER_JAR}"

    info "Vineflower instalado en:"
    info "${VINEFLOWER_JAR}"
}

# ------------------------------------------------------------
# Procesamiento del JAR
# ------------------------------------------------------------

process_jar() {

    local jar_file="$1"

    if [ ! -f "${jar_file}" ]; then
        warn "No existe: ${jar_file}"
        return
    fi

    local filename
    filename="$(basename "${jar_file}")"

    local library_name
    library_name="${filename%.jar}"

    local workspace
    workspace="${OUTPUT_ROOT}/${library_name}"

    info ""
    info "======================================================"
    info "Procesando: ${filename}"
    info "======================================================"

    rm -rf "${workspace}"

    mkdir -p \
        "${workspace}/source" \
        "${workspace}/resources" \
        "${workspace}/metadata" \
        "${workspace}/extracted" \
        "${workspace}/original"

    # --------------------------------------------------------
    # Copia original
    # --------------------------------------------------------

    cp "${jar_file}" "${workspace}/original/"

    # --------------------------------------------------------
    # Extraer JAR
    # --------------------------------------------------------

    info "Extrayendo contenido..."

    unzip -qq \
        "${jar_file}" \
        -d "${workspace}/extracted"

    # --------------------------------------------------------
    # Metadata
    # --------------------------------------------------------

    info "Recuperando metadata..."

    if [ -f "${workspace}/extracted/META-INF/MANIFEST.MF" ]; then
        cp \
            "${workspace}/extracted/META-INF/MANIFEST.MF" \
            "${workspace}/metadata/"
    fi

    if [ -d "${workspace}/extracted/META-INF/maven" ]; then
        cp -R \
            "${workspace}/extracted/META-INF/maven" \
            "${workspace}/metadata/maven"
    fi

    if [ -d "${workspace}/extracted/META-INF/services" ]; then
        cp -R \
            "${workspace}/extracted/META-INF/services" \
            "${workspace}/metadata/services"
    fi

    # --------------------------------------------------------
    # Recursos
    # --------------------------------------------------------

    info "Extrayendo resources..."

    rsync -a \
        --exclude='*.class' \
        "${workspace}/extracted/" \
        "${workspace}/resources/"

    # --------------------------------------------------------
    # Decompilación
    # --------------------------------------------------------

    info "Decompilando bytecode Java..."

    java -jar "${VINEFLOWER_JAR}" \
        -dgs=1 \
        -rsy=1 \
        -lit=1 \
        "${jar_file}" \
        "${workspace}/source"

    # --------------------------------------------------------
    # Información técnica
    # --------------------------------------------------------

    info "Generando inventario..."

    {
        echo "# JAR Reverse Engineering Report"
        echo
        echo "JAR: ${filename}"
        echo
        echo "Generated: $(date -Iseconds)"
        echo
        echo "## Classes"
        echo
        find "${workspace}/extracted" \
            -type f \
            -name "*.class" \
            | sed "s#${workspace}/extracted/##" \
            | sort

    } > "${workspace}/metadata/inventory.txt"

    # --------------------------------------------------------
    # jdeps
    # --------------------------------------------------------

    if command_exists jdeps; then

        info "Analizando dependencias con jdeps..."

        jdeps \
            -recursive \
            -summary \
            "${jar_file}" \
            > "${workspace}/metadata/jdeps-summary.txt" \
            2>&1 || true

        jdeps \
            -recursive \
            "${jar_file}" \
            > "${workspace}/metadata/jdeps-full.txt" \
            2>&1 || true

    else
        warn "jdeps no está disponible. Instala un JDK para obtener análisis de dependencias."
    fi

    # --------------------------------------------------------
    # Estadísticas
    # --------------------------------------------------------

    local classes
    local sources
    local resources

    classes=$(find "${workspace}/extracted" -type f -name "*.class" | wc -l)
    sources=$(find "${workspace}/source" -type f -name "*.java" | wc -l)
    resources=$(find "${workspace}/resources" -type f | wc -l)

    {
        echo "library=${library_name}"
        echo "classes=${classes}"
        echo "decompiled_sources=${sources}"
        echo "resources=${resources}"
    } > "${workspace}/metadata/stats.properties"

    info "Clases encontradas: ${classes}"
    info "Java decompilado: ${sources}"
    info "Resources: ${resources}"

    info "OK: ${workspace}"
}

# ------------------------------------------------------------
# Main
# ------------------------------------------------------------

main() {

    if [ $# -ne 1 ]; then
        echo
        echo "Uso:"
        echo
        echo "  $0 libreria.jar"
        echo
        echo "  $0 ./directorio-librerias"
        echo
        exit 1
    fi

    local input="$1"

    install_dependencies
    install_vineflower

    mkdir -p "${OUTPUT_ROOT}"

    if [ -f "${input}" ]; then

        case "${input}" in
            *.jar)
                process_jar "${input}"
                ;;
            *)
                error "El fichero debe ser .jar"
                ;;
        esac

    elif [ -d "${input}" ]; then

        info "Buscando JARs en ${input}..."

        local count=0

        while IFS= read -r -d '' jar; do

            process_jar "${jar}"

            count=$((count + 1))

        done < <(
            find "${input}" \
                -type f \
                -name "*.jar" \
                -print0
        )

        info ""
        info "Procesados ${count} JAR(s)."

    else
        error "No existe: ${input}"
    fi

    info ""
    info "======================================================"
    info "JAR Intake completado"
    info "======================================================"
    info ""
    info "Workspace:"
    info "${OUTPUT_ROOT}"
    info ""
    info "Este directorio ya puede utilizarse como entrada de CodeToDoc."
}

main "$@"
