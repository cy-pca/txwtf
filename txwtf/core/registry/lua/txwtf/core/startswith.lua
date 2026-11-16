function txwtf.core.startswith(s, target)
   -- similar to python str startswith
   return string.sub(s, 1, string.len(target)) == target
end
