function txwtf.core.tablelength(T)
   -- returns the length of a table like len in python
   local count = 0
   if T == nil then
      return count
   end
   for _ in pairs(T) do count = count + 1 end
   return count
end
