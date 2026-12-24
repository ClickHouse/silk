#pragma once

#include <cstddef>
#include <memory>
#include <new>
#include <type_traits>
#include <utility>

namespace silk
{

/** A heap T built from @p args; null on ENOMEM. T's constructor must not throw. */
template <typename T, typename... Args>
requires std::is_nothrow_constructible_v<T, Args...>
static inline std::unique_ptr<T> makeUnique(Args &&... args) noexcept
{
    return std::unique_ptr<T>(new (std::nothrow) T(std::forward<Args>(args)...));
}

/** A heap array of @p count value-initialized Ts; null on ENOMEM. */
template <typename T>
requires std::is_nothrow_default_constructible_v<T>
static inline std::unique_ptr<T[]> makeArray(size_t count) noexcept
{
    return std::unique_ptr<T[]>(new (std::nothrow) T[count]());
}

/** A heap array of @p count default-initialized Ts, for elements the caller writes before it reads; null on ENOMEM. */
template <typename T>
requires std::is_nothrow_default_constructible_v<T>
static inline std::unique_ptr<T[]> makeArrayForOverwrite(size_t count) noexcept
{
    return std::unique_ptr<T[]>(new (std::nothrow) T[count]);
}

} // namespace silk
