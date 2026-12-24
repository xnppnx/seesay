#
# SPDX-FileCopyrightText: 2026 M5Stack Technology CO LTD
#
# SPDX-License-Identifier: MIT
# Packaging and install layout for CardputerZero Debian builds.

include(GNUInstallDirs)

set(APP_DISPLAY_NAME "SeeSay" CACHE STRING "Human-readable application name used by launchers")
set(APP_DEBIAN_REVISION "rev1" CACHE STRING "Debian package revision/vendor suffix")
set(APP_DEBIAN_ARCHITECTURE "arm64" CACHE STRING "Debian package architecture")
set(APP_MAINTAINER "xnppnx <xnppnx@126.com>" CACHE STRING "Debian package maintainer")
# Official store requires deb filename "<packagename>_<version>-<revision>_<arch>.deb"
# with a lowercase Debian package name. Derive it once, early, for both the
# filename and the internal Package field (project book 8.8.7).
string(TOLOWER "${APP_DISPLAY_NAME}" APP_DEBIAN_PACKAGE_NAME)
string(REGEX REPLACE "[^a-z0-9+.-]" "-" APP_DEBIAN_PACKAGE_NAME "${APP_DEBIAN_PACKAGE_NAME}")
set(APP_PACKAGE_DESCRIPTION "Offline AI visual assistant that tells you what is around you" CACHE STRING "Debian package summary")
# Follow the official CardputerZero app model: apps are launched from their
# .desktop entry by APPLaunch inside the graphical user session. We do NOT ship
# a systemd service (no background_service): that would need a dedicated user,
# would break audio/screen/keyboard access, and would misreport permissions.

set(APP_GENERATED_DIR "${CMAKE_CURRENT_BINARY_DIR}/generated/package")
configure_file(
    "${CMAKE_CURRENT_LIST_DIR}/templates/app.desktop.in"
    "${APP_GENERATED_DIR}/${PROJECT_NAME}.desktop"
    @ONLY
)

install(TARGETS ${PROJECT_NAME}
    RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR}
)

# --- Offline runtime: Python orchestration scripts ---
install(DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/runtime/"
    DESTINATION "${CMAKE_INSTALL_DATADIR}/${APP_NAME}/runtime"
    PATTERN "__pycache__" EXCLUDE
    PATTERN "*.pyc" EXCLUDE
)

# --- Vendored offline payload: Python wheels, model weights, espeak-ng deb ---
# Populated at build time by tools/fetch-offline-payload.sh (see that script and
# docs). When absent, the deb still builds but the on-device flow needs the
# payload installed separately. The CI workflow always fetches it first.
set(SEESAY_PAYLOAD_DIR "${CMAKE_CURRENT_SOURCE_DIR}/payload")
if(EXISTS "${SEESAY_PAYLOAD_DIR}")
    install(DIRECTORY "${SEESAY_PAYLOAD_DIR}/"
        DESTINATION "${CMAKE_INSTALL_DATADIR}/${APP_NAME}/payload"
    )
endif()

install(FILES "${CMAKE_CURRENT_SOURCE_DIR}/config/seesay.conf"
    DESTINATION "/etc"
    RENAME "seesay.conf"
)

install(DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/assets/audio/"
    DESTINATION "${CMAKE_INSTALL_DATADIR}/${APP_NAME}/audio"
    PATTERN ".DS_Store" EXCLUDE
)

# Voice-2 (project book 8.9.2c): Paradee-zh v2.0.0 offline weights.
# libparadee_ffi.so (aarch64) is produced by tools/build-paradee-ffi.sh and
# placed here or in payload/bin/ before packaging; without it, the runtime
# falls back to the legacy espeak-ng independent process (never silent).
install(DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/assets/paradee/"
    DESTINATION "${CMAKE_INSTALL_DATADIR}/${APP_NAME}/paradee"
    PATTERN ".DS_Store" EXCLUDE
)
install(DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/assets/fonts/"
    DESTINATION "${CMAKE_INSTALL_DATADIR}/${APP_NAME}/fonts"
    PATTERN ".DS_Store" EXCLUDE
)
install(DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/assets/images/"
    DESTINATION "${CMAKE_INSTALL_DATADIR}/${APP_NAME}/images"
    PATTERN ".DS_Store" EXCLUDE
)
install(DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/assets/images/"
    DESTINATION "${CMAKE_INSTALL_DATADIR}/APPLaunch/share/images"
    FILES_MATCHING
    PATTERN "seesay*.png"
)

install(FILES "${APP_GENERATED_DIR}/${PROJECT_NAME}.desktop"
    DESTINATION "${CMAKE_INSTALL_DATADIR}/APPLaunch/applications"
)

install(FILES "${CMAKE_CURRENT_SOURCE_DIR}/README.md"
    DESTINATION "${CMAKE_INSTALL_DOCDIR}"
)
install(FILES "${CMAKE_CURRENT_SOURCE_DIR}/assets/fonts/LICENSE.txt"
    DESTINATION "${CMAKE_INSTALL_DOCDIR}"
    RENAME "third-party-assets-license.txt"
)

set(CPACK_GENERATOR "DEB")
set(CPACK_PACKAGING_INSTALL_PREFIX "/usr")
set(CPACK_OUTPUT_FILE_PREFIX "${CMAKE_CURRENT_SOURCE_DIR}/dist")
set(CPACK_PACKAGE_NAME "${APP_DISPLAY_NAME}")
set(CPACK_PACKAGE_VENDOR "${APP_MAINTAINER}")
set(CPACK_PACKAGE_CONTACT "${APP_MAINTAINER}")
set(CPACK_PACKAGE_DESCRIPTION_SUMMARY "${APP_PACKAGE_DESCRIPTION}")
set(CPACK_PACKAGE_VERSION "${PROJECT_VERSION}")
set(CPACK_PACKAGE_FILE_NAME "${APP_DEBIAN_PACKAGE_NAME}_${PROJECT_VERSION}_${APP_DEBIAN_REVISION}_${APP_DEBIAN_ARCHITECTURE}")
set(CPACK_RESOURCE_FILE_LICENSE "${CMAKE_CURRENT_SOURCE_DIR}/assets/fonts/LICENSE.txt")

set(CPACK_DEBIAN_PACKAGE_NAME "${APP_DEBIAN_PACKAGE_NAME}")
set(CPACK_DEBIAN_PACKAGE_VERSION "${PROJECT_VERSION}")
set(CPACK_DEBIAN_PACKAGE_RELEASE "${APP_DEBIAN_REVISION}")
set(CPACK_DEBIAN_PACKAGE_ARCHITECTURE "${APP_DEBIAN_ARCHITECTURE}")
set(CPACK_DEBIAN_PACKAGE_MAINTAINER "${APP_MAINTAINER}")
set(CPACK_DEBIAN_PACKAGE_SECTION "utils")
set(CPACK_DEBIAN_PACKAGE_PRIORITY "optional")
set(APP_DEBIAN_DEPENDS "libc6, libstdc++6, libgcc-s1, libfreetype6, libpng16-16, libjpeg62-turbo, zlib1g, espeak-ng")
if(FMT_INCLUDE_DIR AND FMT_LIBRARY)
    string(APPEND APP_DEBIAN_DEPENDS ", libfmt10")
endif()
set(CPACK_DEBIAN_PACKAGE_DEPENDS "${APP_DEBIAN_DEPENDS}")
set(CPACK_DEBIAN_PACKAGE_SHLIBDEPS OFF)
set(CPACK_DEBIAN_PACKAGE_CONTROL_STRICT_PERMISSION TRUE)

configure_file(
    "${CMAKE_CURRENT_LIST_DIR}/templates/conffiles.in"
    "${APP_GENERATED_DIR}/conffiles"
    @ONLY
)
# postinst auto-installs the bundled offline Python wheels so the deb works
# right after dpkg -i (project book 11.1 #8). Must be executable for dpkg.
configure_file(
    "${CMAKE_CURRENT_LIST_DIR}/templates/postinst.in"
    "${APP_GENERATED_DIR}/postinst"
    @ONLY
)
file(CHMOD "${APP_GENERATED_DIR}/postinst" PERMISSIONS
     OWNER_READ OWNER_WRITE OWNER_EXECUTE GROUP_READ GROUP_EXECUTE WORLD_READ WORLD_EXECUTE)
set(CPACK_DEBIAN_PACKAGE_CONTROL_EXTRA
    "${APP_GENERATED_DIR}/conffiles"
    "${APP_GENERATED_DIR}/postinst"
)

include(CPack)
